/**
 * 画布 spec 契约用例 — 锁"只交拓扑、不交样式"这条硬门（ui-vis-library-style §1）。
 *
 * 与后端 `tests/test_render_diagram.py` 同一批判据：两份实现必须同进同退，
 * 否则会出现"服务端放行、前端拒收"或反之的形状分裂。
 */
import { describe, expect, it } from 'vitest';
import { autoLegend, DIAGRAM_LIMITS, parseDiagramSpec } from '../diagramSpec';

const BASE = {
  kind: 'state_machine',
  title: '案例订单状态流转',
  lanes: [{ key: 'case', label: '案例' }, { key: 'order', label: '订单' }],
  nodes: [
    { key: 'draft', label: '仅表单', sub: '创建未扫描', kind: 'start', lane: 'case' },
    { key: 'todo', label: '需处理', lane: 'case' },
    { key: 'sent', label: '已发送', kind: 'start', lane: 'order' },
  ],
  edges: [
    { from: 'draft', to: 'todo', num: 1, label: '开始处理' },
    { from: 'todo', to: 'sent', num: 4, style: 'dashed' },
  ],
  legend: [{ num: 1, text: '开始处理：本地端开始处理案例' }],
  notes: ['案例与订单为 1:N'],
};

const clone = () => JSON.parse(JSON.stringify(BASE));

describe('parseDiagramSpec 正例', () => {
  it('合法拓扑通过，连线线型保留', () => {
    const { spec, errors } = parseDiagramSpec(clone());
    expect(errors).toEqual([]);
    expect(spec?.kind).toBe('state_machine');
    expect(spec?.edges[1].style).toBe('dashed');
    expect(spec?.nodes).toHaveLength(3);
  });

  it('图型别名归一（模型常写 StateDiagram / 时序）', () => {
    const raw = clone(); raw.kind = 'StateDiagram';
    expect(parseDiagramSpec(raw).spec?.kind).toBe('state_machine');
    raw.kind = 'mind';
    expect(parseDiagramSpec(raw).spec?.kind).toBe('mindmap');
  });

  it('style_ref 透传（它是字模引用，不是样式值）', () => {
    const raw = clone(); raw.style_ref = 'ds_compact';
    expect(parseDiagramSpec(raw).spec?.style_ref).toBe('ds_compact');
  });
});

describe('parseDiagramSpec 拒收', () => {
  it('颜色/尺寸字面值一律拒，并指到具体位置', () => {
    const raw = clone();
    raw.nodes[0].color = '#0037CB';
    raw.edges[0].width = 3;
    const { spec, errors } = parseDiagramSpec(raw);
    expect(spec).toBeUndefined();
    expect(errors[0]).toContain('不接受颜色/尺寸');
    expect(errors[0]).toContain('spec.nodes[0].color');
  });

  it('连线 style 合法、节点 style 拒（线型是拓扑语义，不是样式）', () => {
    const raw = clone();
    raw.nodes[1].style = 'dashed';
    expect(parseDiagramSpec(raw).errors.join()).toContain('不接受 style 键');
  });

  it('端点悬空硬拒（宁缺勿画出没有终点的箭头）', () => {
    const raw = clone();
    raw.edges.push({ from: 'todo', to: 'ghost' });
    expect(parseDiagramSpec(raw).errors.join()).toContain('终点悬空：ghost');
  });

  it('未声明的泳道引用被拒', () => {
    const raw = clone();
    raw.nodes[1].lane = 'notDeclared';
    expect(parseDiagramSpec(raw).errors.join()).toContain('不存在的泳道');
  });

  it('超预算被拒并给出路', () => {
    const raw = clone();
    raw.nodes = Array.from({ length: DIAGRAM_LIMITS.nodes + 1 },
      (_, i) => ({ key: `n${i}`, label: `状态${i}` }));
    expect(parseDiagramSpec(raw).errors.join()).toContain('超出上限');
  });

  it('非对象入参不崩', () => {
    expect(parseDiagramSpec(null).errors.length).toBeGreaterThan(0);
    expect(parseDiagramSpec([]).errors.length).toBeGreaterThan(0);
  });
});

describe('警告不阻断（可诊断而非静默）', () => {
  it('编号没有 legend 说明时给 warning，但仍出图', () => {
    const { spec, errors, warnings } = parseDiagramSpec(clone());
    expect(errors).toEqual([]);
    expect(spec).toBeTruthy();
    expect(warnings.join()).toContain('4');
  });

  it('autoLegend 在没有 legend 时按边编号汇总', () => {
    const raw = clone(); delete raw.legend;
    const { spec } = parseDiagramSpec(raw);
    const items = autoLegend(spec!);
    expect(items.map((i) => i.num)).toEqual([1, 4]);
    expect(items[0].text).toBe('开始处理');
  });
});
