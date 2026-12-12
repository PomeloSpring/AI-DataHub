import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ModelGraphTab } from '../ModelAssetTabs';

/**
 * 关系图谱「节点详情」回归。
 *
 * 用户原话：「图谱中这些 a05,a06，还有规则的 r05 什么的都是编号，怎么看具体的值或者内容呢，
 * 能显示出来吗，如果内容太多可以选择点击后显示单个具体值」。
 *
 * 锁三条：
 * ① 详情面板显示的是具体内容（步骤序号/执行通道/触发条件…），字段名给人看中文，
 *    内部编号只作次要信息（title），不当标题也不当内容；
 * ② 同一邻居只算一次：stepOfFlow/hasFlowStep 是双向边，各投一条，不去重会把
 *    「2 个步骤」画成 4 个 chip；
 * ③ 邻居 chip 可点击下钻看单个节点的具体内容，并可原路返回。
 */
const h = vi.hoisted(() => ({
  kgProps: [] as any[],
  graphData: null as any,
  fetchGraphData: vi.fn(),
}));

vi.mock('@/api/client', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('@/stores/graphStore', () => ({
  useGraphStore: () => ({ graphData: h.graphData, fetchGraphData: h.fetchGraphData }),
}));
vi.mock('@/components/graph/KnowledgeGraph', () => ({
  default: (props: any) => { h.kgProps.push(props); return null; },
  NODE_CONFIG: {
    Scenario: { label: '场景', color: '#6366f1' },
    FlowStep: { label: '流程步骤', color: '#0ea5e9' },
  },
}));
// 不渲染 SPARQL 入口：本文件只测详情面板
vi.mock('@/stores/permissionStore', () => ({ hasPerm: () => false }));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(), dismiss: vi.fn(),
  }),
}));

const SCENARIO = 'adh:scenario:user_s03';
const STEP = 'adh:fstep:user_s03__1';

const FLOW_GRAPH = {
  nodes: [
    {
      id: SCENARIO, label: 'Scenario',
      properties: {
        label: '员工离职注销账户',
        comment: '员工离职时注销其账户',
        scenario_trigger: '员工提交离职申请',
        scenario_result: '账户被注销且不可登录',
      },
    },
    {
      id: STEP, label: 'FlowStep',
      properties: {
        label: '禁用账户',
        comment: '「禁用账户」：账户进入已禁用',
        step_order: '1',
        step_channel: 'ai',
        step_produces: '禁用结果',
        action_key: 'user.a05',
      },
    },
  ],
  edges: [
    // 双向边各一条：去重后该邻居只能出现一次
    { id: 'e1', source: STEP, target: SCENARIO, type: '流程步骤', properties: {} },
    { id: 'e2', source: SCENARIO, target: STEP, type: '任务流步骤', properties: {} },
  ],
  stats: { node_count: 2, relationship_count: 2, labels: [], connected: true },
};

const BASE = { datasourceId: 0, kind: 'business' as const, modelId: 1789467214865307 };

/** 模拟画布上点选节点（KnowledgeGraphView 的 onNodeSelect 口径） */
const selectNode = async (node: { id: string; label: string; properties: any }) => {
  await waitFor(() => expect(h.kgProps.length).toBeGreaterThan(0));
  const props = h.kgProps[h.kgProps.length - 1];
  act(() => props.onNodeSelect(node));
};

beforeEach(() => {
  vi.clearAllMocks();
  h.kgProps = [];
  h.graphData = FLOW_GRAPH;
  h.fetchGraphData.mockResolvedValue(undefined);
});
afterEach(cleanup);

describe('ModelGraphTab · 节点详情', () => {
  it('同一邻居只出现一次（双向边不得把 1 个步骤画成 2 个 chip）', async () => {
    render(<ModelGraphTab {...BASE} />);
    await selectNode(FLOW_GRAPH.nodes[0]);

    expect(screen.getAllByText('禁用账户')).toHaveLength(1);
  });

  it('详情显示具体内容：字段名走中文，编号只作次要信息', async () => {
    render(<ModelGraphTab {...BASE} />);
    await selectNode(FLOW_GRAPH.nodes[1]);

    // 标题用业务名，裸 id 只进 title
    expect(screen.getByTitle(STEP)).toHaveTextContent('禁用账户');
    // 字段名给人看中文，值是具体内容（值落在 dd 里，避开分组标题里的计数）
    expect(screen.getByText('步骤序号')).toBeInTheDocument();
    expect(screen.getByText('1', { selector: 'dd' })).toBeInTheDocument();
    expect(screen.getByText('执行通道')).toBeInTheDocument();
    expect(screen.getByText('AI 可直接执行')).toBeInTheDocument();
    expect(screen.getByText('产出')).toBeInTheDocument();
    expect(screen.getByText('禁用结果')).toBeInTheDocument();
    // 动作编号保留为可排查的次要信息，不当标题
    expect(screen.getByText('动作标识')).toBeInTheDocument();
    expect(screen.getByText('user.a05')).toBeInTheDocument();
  });

  it('点击邻居 chip 下钻看单个节点内容，并可原路返回', async () => {
    render(<ModelGraphTab {...BASE} />);
    await selectNode(FLOW_GRAPH.nodes[0]);
    expect(screen.getByText('触发条件')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: '禁用账户' }));
    // 进去后看到的是该步骤自己的内容
    expect(screen.getByText('步骤序号')).toBeInTheDocument();
    expect(screen.queryByText('触发条件')).toBeNull();

    await userEvent.click(screen.getByRole('button', { name: '返回' }));
    expect(screen.getByText('触发条件')).toBeInTheDocument();
  });
});
