/**
 * 画布连线的避障路由用例 — 锁"复杂图遮挡严重"这类缺陷不回潮。
 *
 * 三条断言各对一个真实症状：
 * 1. 跨组长边不得穿过中间节点（旧版只画锚点直连贝塞尔，完全不看中间有没有节点）；
 * 2. 同一对节点上的双向边必须错开（旧版两条线重合成一条，看不出有回边）；
 * 3. 躲不开时退回曲线而不是丢边（no-silent-degradation：宁可看见穿模的线，
 *    也不能让"合作关系"这条边在图上凭空消失）。
 */
import { describe, expect, it } from 'vitest';
import { layoutDiagram, measureText, type DiagramLayout, type LayoutTokens } from '../diagramLayout';
import type { DiagramSpec } from '../diagramSpec';

const TOKENS: LayoutTokens = {
  nodeFontSize: 13, nodePadding: 16, nodeMinWidth: 150, nodeMinHeight: 58,
  labelFontSize: 12, titleFontSize: 14, laneTitleFontSize: 12, lanePadding: 22,
  ranksep: 92, nodesep: 40, edgeCurvature: 0.5, badgeSize: 16, edgeLabelFontSize: 11,
};

/** 采样折线/曲线上的点：路径字符串里抽出所有数字对近似当作途经点即可判定穿模。 */
function pathPoints(path: string): { x: number; y: number }[] {
  const nums = path.match(/-?\d+(?:\.\d+)?/g)?.map(Number) ?? [];
  const pts: { x: number; y: number }[] = [];
  for (let i = 0; i + 1 < nums.length; i += 2) pts.push({ x: nums[i], y: nums[i + 1] });
  return pts;
}

function insideNode(p: { x: number; y: number }, layout: DiagramLayout, except: string[]): boolean {
  return layout.nodes
    .filter((n) => !except.includes(n.key))
    .some((n) => p.x > n.x + 2 && p.x < n.x + n.w - 2 && p.y > n.y + 2 && p.y < n.y + n.h - 2);
}

describe('band 布局的连线避障', () => {
  /** 同一道内 a → c → d → b 成链，再加一条 a→b 捷径：
     直连就是一条水平线，必然从 c、d 身上压过去（真实“遮挡严重”的形状）。*/
  const spec: DiagramSpec = {
    kind: 'state_machine',
    title: '遮挡用例',
    lanes: [{ key: 'l1', label: '道一' }, { key: 'l2', label: '道二' }],
    nodes: [
      { key: 'a', label: '起点', lane: 'l1' },
      { key: 'c', label: '中间态', lane: 'l1' },
      { key: 'd', label: '被跨越', lane: 'l1' },
      { key: 'b', label: '终点', lane: 'l1' },
      { key: 'z', label: '无关节点', lane: 'l2' },
    ],
    edges: [
      { from: 'a', to: 'c' }, { from: 'c', to: 'd' }, { from: 'd', to: 'b' },
      { from: 'a', to: 'b', label: '捷径跨道' },
    ],
  } as unknown as DiagramSpec;
  const layout = layoutDiagram(spec, TOKENS);

  it('长边不穿过非端点节点', () => {
    const edge = layout.edges.find((e) => e.from === 'a' && e.to === 'b')!;
    expect(edge).toBeTruthy();
    const pts = pathPoints(edge.path);
    const hits = pts.filter((p) => insideNode(p, layout, ['a', 'b']));
    expect(hits).toEqual([]);
  });

  it('因为要绕行，走的是折线（含圆角拐点 Q）而不是原始贝塞尔', () => {
    const edge = layout.edges.find((e) => e.from === 'a' && e.to === 'b')!;
    expect(edge.path).toContain('Q');
    expect(edge.path).not.toContain(' C ');
  });

  it('标签落在真实路径上且不叠在别的节点里', () => {
    const edge = layout.edges.find((e) => e.from === 'a' && e.to === 'b')!;
    expect(edge.labelPos).toBeTruthy();
    expect(insideNode(edge.labelPos!, layout, ['a', 'b'])).toBe(false);
  });

  it('不穿模的短边仍保持曲线（不把整张图都改成直角线）', () => {
    const edge = layout.edges.find((e) => e.from === 'a' && e.to === 'c')!;
    expect(edge.path).toContain(' C ');
  });
});

describe('同一对节点上的多条线', () => {
  const spec = {
    kind: 'state_machine',
    lanes: [{ key: 'l1', label: '道一' }, { key: 'l2', label: '道二' }],
    nodes: [{ key: 'a', label: '牙医', lane: 'l1' }, { key: 'b', label: '患者', lane: 'l2' }],
    edges: [{ from: 'a', to: 'b', label: '主治医生' }, { from: 'b', to: 'a', label: '患者' }],
  } as unknown as DiagramSpec;
  const layout = layoutDiagram(spec, TOKENS);

  it('双向边必须错开（两条路径的起点不同）', () => {
    const [e1, e2] = layout.edges;
    expect(e1.path).not.toBe(e2.path);
    const p1 = pathPoints(e1.path)[0];
    const p2 = pathPoints(e2.path)[0];
    expect(Math.abs(p1.y - p2.y) + Math.abs(p1.x - p2.x)).toBeGreaterThan(6);
  });
});

describe('分组（架构/关系图）不再被当泳道排', () => {
  /** 真实形状：三个分组、成员间多对多交叉。旧版走 band → 节点压成横条、
     道宽按估算拉开（右边一大块空）、跳道长边插到下一道标题上。*/
  const spec = {
    kind: 'architecture',
    groups: [{ key: 'auth', label: '组织与权限' }, { key: 'clinic', label: '患者与牙师' }, { key: 'case', label: '案例与订单' }],
    nodes: [
      { key: 'u', label: '用户', group: 'auth' }, { key: 'ur', label: '用户角色关系', group: 'auth' },
      { key: 'r', label: '角色', group: 'auth' }, { key: 'c', label: '企业', group: 'auth' },
      { key: 'p', label: '患者', group: 'clinic' }, { key: 'd', label: '牙医', group: 'clinic' },
      { key: 'co', label: '合作关系', group: 'clinic' },
      { key: 'cs', label: '案例', group: 'case' }, { key: 'f', label: '案例文件', group: 'case' },
    ],
    edges: [
      { from: 'u', to: 'ur', label: '用户角色' }, { from: 'ur', to: 'r', label: '授予角色' },
      { from: 'u', to: 'c', label: '所属企业' }, { from: 'r', to: 'c', label: '所属企业' },
      { from: 'd', to: 'p', label: '主治医生' }, { from: 'co', to: 'd', label: '合作配对' },
      { from: 'co', to: 'p', label: '患者' }, { from: 'cs', to: 'f', label: '1:含' },
      { from: 'u', to: 'cs', label: '创建案例' }, { from: 'd', to: 'cs', label: '服务案例' },
    ],
  } as unknown as DiagramSpec;
  const layout = layoutDiagram(spec, TOKENS);

  it('走 dagre 引擎（全局分层），而不是 band', () => {
    expect(layout.engine).toBe('dagre');
  });

  it('分组框紧贴成员包围盒，不留右侧幻影宽度', () => {
    layout.bands.filter((b) => b.w > 0).forEach((b) => {
      const items = layout.nodes.filter((n) => n.band === b.key);
      const contentW = Math.max(...items.map((n) => n.x + n.w)) - Math.min(...items.map((n) => n.x));
      // 允许 lanePadding 左右各一份的余量，不得超出两倍 padding 以上
      expect(b.w).toBeLessThanOrEqual(contentW + 2 * Math.max(TOKENS.lanePadding, 18) + 2);
    });
  });

  it('分组标题带不被连线穿过', () => {
    const titles = layout.bands.filter((b) => b.label && b.w > 0);
    expect(titles.length).toBeGreaterThan(0);
    const titleBoxes = titles.map((b) => ({ x: b.x + 8, y: b.y + 6, w: 200, h: 18 }));
    let hits = 0;
    for (const e of layout.edges) {
      for (const p of pathPoints(e.path)) {
        for (const r of titleBoxes) {
          if (p.x <= r.x || p.x >= r.x + r.w || p.y <= r.y || p.y >= r.y + r.h) continue;
          // 标题带被节点盖住时不算"裸露标题"：那种形状下连线穿过的是节点区本身。
          // （原写法把 `r` 用在 titleBoxes.some 之外，编译不过 —— 见本次修复说明）
          const covered = layout.nodes.some(
            (n) => n.x < r.x + 4 && n.x + n.w > r.x + r.w - 4
              && n.y < r.y + r.h && n.y + n.h > r.y);
          if (!covered) hits += 1;
        }
      }
    }
    expect(hits).toBe(0);
  });

  it('连线不穿过非端点节点（dagre 折点真的被用上了）', () => {
    let hits = 0;
    for (const e of layout.edges) {
      if (e.from === e.to) continue;
      if (pathPoints(e.path).some((p) => insideNode(p, layout, [e.from, e.to]))) hits += 1;
    }
    expect(hits).toBe(0);
  });
});

describe('密集状态机：标签与编号不得互相叠成一团', () => {
  /** 用户实测形状：两条泳道、13 个带编号转移。上一版只避节点不避标签，
     导致“接受订单/开始处理/发货/取消订单/完成订单”全堆在同一处。*/
  const spec = {
    kind: 'state_machine',
    lanes: [{ key: 'case', label: '案例 Case' }, { key: 'order', label: '订单 Order' }],
    nodes: [
      { key: 'draft', label: '仅表单', sub: '创建未扫描', kind: 'start', lane: 'case' },
      { key: 'todo', label: '需处理', sub: '扫描完未优化', lane: 'case' },
      { key: 'done', label: '已完成', kind: 'terminal', lane: 'case' },
      { key: 'sent', label: '已发送', kind: 'start', lane: 'order' },
      { key: 'accepted', label: '已接受', lane: 'order' },
      { key: 'shipped', label: '已发货', lane: 'order' },
      { key: 'closed', label: '已关闭', kind: 'terminal', lane: 'order' },
      { key: 'cancelled', label: '已取消', kind: 'error', lane: 'order' },
    ],
    edges: [
      { from: 'draft', to: 'todo', num: 1, label: '开始处理' },
      { from: 'todo', to: 'done', num: 2, label: '完成案例' },
      { from: 'done', to: 'sent', num: 4, label: '发送订单', style: 'dashed' },
      { from: 'sent', to: 'accepted', num: 7, label: '接受订单' },
      { from: 'accepted', to: 'shipped', num: 9, label: '发货' },
      { from: 'shipped', to: 'closed', num: 13, label: '完成订单' },
      { from: 'sent', to: 'cancelled', num: 10, label: '取消订单' },
      { from: 'accepted', to: 'cancelled', num: 12, label: '取消订单' },
      { from: 'cancelled', to: 'todo', num: 5, label: '释放案例', style: 'dashed' },
    ],
  } as unknown as DiagramSpec;
  const layout = layoutDiagram(spec, TOKENS);

  it('任意两个边标签盒子不互相重叠', () => {
    const boxes = layout.edges.filter((e) => e.label && e.labelPos).map((e) => {
      const p = e.labelPos!;
      return { x: p.x - measureText(e.label!, 11) / 2, y: p.y - 9, w: measureText(e.label!, 11), h: 18, label: e.label };
    });
    const clashes: string[] = [];
    for (let i = 0; i < boxes.length; i += 1) for (let j = i + 1; j < boxes.length; j += 1) {
      const a = boxes[i]; const b = boxes[j];
      if (a.x < b.x + b.w - 2 && a.x + a.w - 2 > b.x && a.y < b.y + b.h - 2 && a.y + a.h - 2 > b.y) {
        clashes.push(`${a.label}×${b.label}`);
      }
    }
    expect(clashes).toEqual([]);
  });

  it('编号圆徽不压在别的标签上', () => {
    const labels = layout.edges.filter((e) => e.label && e.labelPos)
      .map((e) => ({ x: e.labelPos!.x - measureText(e.label!, 11) / 2, y: e.labelPos!.y - 9, w: measureText(e.label!, 11), h: 18 }));
    const hits = layout.edges.filter((e) => e.badgePos && e.label).map((e) => {
      const b = e.badgePos!;
      return labels.filter((l) => b.x > l.x && b.x < l.x + l.w && b.y > l.y && b.y < l.y + l.h).length;
    }).reduce((s, n) => s + n, 0);
    expect(hits).toBe(0);
  });

  it('标签仍然不压在节点上', () => {
    layout.edges.filter((e) => e.labelPos).forEach((e) => {
      expect(insideNode(e.labelPos!, layout, [e.from, e.to])).toBe(false);
    });
  });
});

describe('躲不开时不丢边（fail-soft 但显式）', () => {
  it('密集图里每条边都仍有 path，且数量与 spec 一致', () => {
    const nodes = Array.from({ length: 10 }, (_, i) => ({ key: `n${i}`, label: `节点${i}`, lane: i < 5 ? 'l1' : 'l2' }));
    const edges = [];
    for (let i = 0; i < 10; i += 1) for (let j = 0; j < 10; j += 1) {
      if (i !== j && (i * 7 + j) % 3 === 0) edges.push({ from: `n${i}`, to: `n${j}`, label: `关系${i}${j}` });
    }
    const spec = {
      kind: 'architecture', lanes: [{ key: 'l1', label: '上' }, { key: 'l2', label: '下' }], nodes, edges,
    } as unknown as DiagramSpec;
    const layout = layoutDiagram(spec, TOKENS);
    expect(layout.edges).toHaveLength(edges.length);
    layout.edges.forEach((e) => {
      expect(e.path.startsWith('M')).toBe(true);
      expect(e.path.length).toBeGreaterThan(10);
    });
  });
});
