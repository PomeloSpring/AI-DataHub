import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import KnowledgeGraphView from './KnowledgeGraph';
import { t } from '@/i18n/runtime';

const { graphData, fitView, lastProps } = vi.hoisted(() => ({
  fitView: vi.fn(),
  lastProps: {} as any,
  graphData: {
    nodes: ['订单', '客户', '商品'].map((name) => ({
      id: name, label: 'Object', properties: { label: name, object_key: name },
    })),
    edges: [
      { id: 'order-customer', source: '订单', target: '客户', type: '属于', properties: { cardinality: 'N:1' } },
      { id: 'customer-product', source: '客户', target: '商品', type: '关注', properties: {} },
    ],
  },
}));

/** 骨架门槛的图：4 个对象 + 160 个指标（叶子 ≥ hub×3 且总节点 ≥ 150）。 */
function buildSkeletonGraph() {
  const nodes: any[] = [];
  const edges: any[] = [];
  const hubs = ['订单', '客户', '商品', '设备'];
  hubs.forEach((name) => nodes.push({ id: name, label: 'Object', properties: { label: name } }));
  for (let i = 0; i < 160; i++) {
    const id = `metric:${i}`;
    nodes.push({ id, label: 'Metric', properties: { label: `指标${i}` } });
    edges.push({ id: `e-${id}`, source: hubs[i % hubs.length], target: id, type: '定义', properties: {} });
  }
  edges.push({ id: 'order-customer', source: '订单', target: '客户', type: '属于', properties: {} });
  return { nodes, edges };
}

vi.mock('@/stores/graphStore', () => ({ useGraphStore: () => ({ graphData }) }));
// jsdom 没有 canvas 2d 上下文，缩略图每帧绘制会刷屏 "Not implemented: getContext"；
// 缩略图本身无断言（视口框走 imperative style），这里只把它从渲染面摘掉。
vi.mock('./GraphMiniMap', async () => {
  const { forwardRef } = await import('react');
  return { __esModule: true, default: forwardRef(() => null) };
});
vi.mock('@xyflow/react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@xyflow/react')>();
  return {
    ...actual,
    useReactFlow: () => ({
      fitView, zoomIn: vi.fn(), zoomOut: vi.fn(),
      setViewport: vi.fn(), setCenter: vi.fn(), getZoom: () => 1,
    }),
    ReactFlowProvider: ({ children }: any) => <>{children}</>,
    EdgeLabelRenderer: ({ children }: any) => <>{children}</>,
    Handle: ({ position, type }: any) => <i data-testid={`handle-${type}`} data-position={position} />,
    Background: () => null,
    Controls: () => null,
    MiniMap: () => null,
    ReactFlow: ({ nodes, edges, nodeTypes, edgeTypes, children, ...handlers }: any) => {
      Object.assign(lastProps, handlers, { nodes, edges });
      return (
        <div>
          <button onClick={handlers.onPaneClick}>{t("k_06aa7a8aff")}</button>
          {nodes.map((node: any) => {
            const Component = nodeTypes[node.type];
            return <div key={node.id} data-testid={`node-${node.id}`} style={node.style}
              onClick={(event) => handlers.onNodeClick(event, node)}
              onMouseEnter={(event) => handlers.onNodeMouseEnter?.(event, node)}
              onMouseLeave={(event) => handlers.onNodeMouseLeave?.(event, node)}>
              <Component {...node} />
            </div>;
          })}
          {edges.map((edge: any) => {
            const Component = edgeTypes[edge.type];
            return <svg key={edge.id} data-testid={`edge-${edge.id}`}>
              <Component {...edge} sourceX={10} sourceY={10} targetX={200} targetY={200}
                sourcePosition={actual.Position.Bottom} targetPosition={actual.Position.Top} />
            </svg>;
          })}
          {children}
        </div>
      );
    },
  };
});

afterEach(cleanup);

const renderGraph = (props: Partial<React.ComponentProps<typeof KnowledgeGraphView>> = {}) =>
  render(<KnowledgeGraphView graphType="ontology-overview" viewMode="edit" isLoading={false} {...props} />);

describe('图谱可读性', () => {
  it('连线明确禁用填充并保持细线，避免曲线被填成黑色块', async () => {
    renderGraph();
    await screen.findByTestId('edge-order-customer');
    const path = document.getElementById('order-customer');
    expect(path).not.toBeNull();
    expect(path).toHaveStyle({ fill: 'none', strokeWidth: '1.2' });
    expect(path).toHaveClass('react-flow__edge-path');
  });

  it('纵向布局的卡片使用上下连接点', async () => {
    renderGraph();
    await waitFor(() => expect(screen.getAllByTestId('handle-source').length).toBeGreaterThan(0));
    screen.getAllByTestId('handle-source').forEach((handle) => expect(handle).toHaveAttribute('data-position', 'bottom'));
    screen.getAllByTestId('handle-target').forEach((handle) => expect(handle).toHaveAttribute('data-position', 'top'));
  });

  it('默认不堆叠关系名，可切换显示全部关系名且不删除任何边', async () => {
    renderGraph();
    await waitFor(() => expect(screen.getAllByTestId(/^edge-/)).toHaveLength(2));
    expect(screen.queryByText('属于 · N:1')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '显示全部关系名' }));
    expect(await screen.findByText('属于 · N:1')).toBeInTheDocument();
    expect(screen.getByText('关注')).toBeInTheDocument();
    expect(screen.getAllByTestId(/^edge-/)).toHaveLength(2);
  });

  it('选中节点聚焦直接关系，点击空白恢复总览', async () => {
    renderGraph();
    fireEvent.click(await screen.findByTestId('node-订单'));
    expect(await screen.findByText('属于 · N:1')).toBeInTheDocument();
    expect(screen.queryByText('关注')).not.toBeInTheDocument();
    expect(document.getElementById('customer-product')).toHaveStyle({ opacity: '0.12' });
    expect(screen.getByTestId('node-商品')).toHaveStyle({ opacity: '0.3' });
    fireEvent.click(screen.getByRole('button', { name: '画布空白' }));
    await waitFor(() => expect(screen.queryByText('属于 · N:1')).not.toBeInTheDocument());
    expect(document.getElementById('customer-product')).toHaveStyle({ opacity: '0.65' });
  });

  it('悬停节点临时显示相关关系，移出后恢复', async () => {
    renderGraph();
    fireEvent.mouseEnter(await screen.findByTestId('node-订单'));
    expect(await screen.findByText('属于 · N:1')).toBeInTheDocument();
    fireEvent.mouseLeave(screen.getByTestId('node-订单'));
    await waitFor(() => expect(screen.queryByText('属于 · N:1')).not.toBeInTheDocument());
  });
});

describe('千级节点渲染性能', () => {
  it('开启视口裁剪：只挂载视口内的节点与边', async () => {
    renderGraph();
    await screen.findByTestId('node-订单');
    expect(lastProps.onlyRenderVisibleElements).toBe(true);
  });

  it('只读视图不渲染连接点（每节点省 2 个 DOM）', async () => {
    renderGraph({ viewMode: 'view' });
    await screen.findByTestId('node-订单');
    expect(screen.queryAllByTestId('handle-source')).toHaveLength(0);
    expect(screen.queryAllByTestId('handle-target')).toHaveLength(0);
  });

  it('派生层引用稳定：图例隐藏某一类型时，其余节点对象保持同一引用（不触发全量重渲染）', async () => {
    const big = buildSkeletonGraph();
    graphData.nodes = big.nodes as any;
    graphData.edges = big.edges as any;
    renderGraph({ defaultCollapsed: false });
    await screen.findByTestId('node-metric:0');
    const before = new Map<string, any>(
      (lastProps.nodes as any[]).map((node) => [node.id, node]),
    );
    fireEvent.click(screen.getByRole('button', { name: /指标/ }));
    await waitFor(() => expect(screen.queryByTestId('node-metric:0')).not.toBeInTheDocument());
    const after = lastProps.nodes as any[];
    expect(after).toHaveLength(4);
    after.forEach((node) => expect(node).toBe(before.get(node.id)));
  });
});

/** 两种叶子类型的骨架图：4 个对象 + 160 指标 + 40 维度（验证图例开关互不影响）。 */
function buildTwoTypeSkeletonGraph() {
  const nodes: any[] = [];
  const edges: any[] = [];
  const hubs = ['订单', '客户', '商品', '设备'];
  hubs.forEach((name) => nodes.push({ id: name, label: 'Object', properties: { label: name } }));
  for (let i = 0; i < 160; i++) {
    const id = `metric:${i}`;
    nodes.push({ id, label: 'Metric', properties: { label: `指标${i}` } });
    edges.push({ id: `e-${id}`, source: hubs[i % hubs.length], target: id, type: '定义', properties: {} });
  }
  for (let i = 0; i < 40; i++) {
    const id = `dimension:${i}`;
    nodes.push({ id, label: 'Dimension', properties: { label: `维度${i}` } });
    edges.push({ id: `e-${id}`, source: hubs[i % hubs.length], target: id, type: '定义', properties: {} });
  }
  return { nodes, edges };
}

/** 多跳语义链：对象 ← 场景 ← 任务流 ← 流程步骤（TaskFlow/FlowStep 隔 2~3 跳），外加一个孤立术语。 */
function buildFlowGraph() {
  const nodes: any[] = [
    { id: '订单', label: 'Object', properties: { label: '订单' } },
    { id: '客户', label: 'Object', properties: { label: '客户' } },
    { id: '商品', label: 'Object', properties: { label: '商品' } },
    { id: 'scenario:ops', label: 'Scenario', properties: { label: '指标口径认证' } },
    { id: 'flow:ops', label: 'TaskFlow', properties: { label: '指标口径认证' } },
    { id: 'step:1', label: 'FlowStep', properties: { label: '保存指标' } },
    { id: 'step:2', label: 'FlowStep', properties: { label: '保存维度' } },
    { id: 'term:孤立', label: 'Term', properties: { label: '孤立术语' } },
  ];
  const edges: any[] = [
    { id: 'e-uses-object', source: 'scenario:ops', target: '订单', type: '场景对象', properties: {} },
    { id: 'e-flow-of', source: 'flow:ops', target: 'scenario:ops', type: '任务流', properties: {} },
    { id: 'e-step-1', source: 'step:1', target: 'flow:ops', type: '流程步骤', properties: {} },
    { id: 'e-step-2', source: 'step:2', target: 'flow:ops', type: '流程步骤', properties: {} },
  ];
  return { nodes, edges };
}

describe('多跳语义节点也归簇（任务流/流程步骤）', () => {
  it('全部展开/全部收起管得住隔两跳以上的任务流与流程步骤', async () => {
    const g = buildFlowGraph();
    graphData.nodes = g.nodes as any;
    graphData.edges = g.edges as any;
    renderGraph({ defaultCollapsed: true });
    await screen.findByTestId('node-订单');

    // 默认收起：只画 3 个对象骨架；场景/任务流/步骤全部收起，hub 上明示还有 4 项没展开
    expect(screen.queryByTestId('node-scenario:ops')).not.toBeInTheDocument();
    expect(screen.queryByTestId('node-flow:ops')).not.toBeInTheDocument();
    expect(screen.queryByTestId('node-step:1')).not.toBeInTheDocument();
    expect(screen.getByText('+4')).toBeInTheDocument();
    expect(screen.getByText(/渲染 4\/8 节点/)).toBeInTheDocument();
    // 无归属的孤立术语不假装被收起：始终可见
    expect(screen.getByTestId('node-term:孤立')).toBeInTheDocument();

    // 全部展开 → 多跳叶子全部出现
    fireEvent.click(screen.getByRole('button', { name: '全部展开' }));
    await waitFor(() => expect(screen.getByTestId('node-step:2')).toBeInTheDocument());
    expect(screen.getByTestId('node-flow:ops')).toBeInTheDocument();
    expect(screen.getByTestId('node-scenario:ops')).toBeInTheDocument();
    expect(screen.getByText(/渲染 8\/8 节点/)).toBeInTheDocument();

    // 全部收起 → 回到骨架，一个都不留
    fireEvent.click(screen.getByRole('button', { name: '全部收起' }));
    await waitFor(() => expect(screen.queryByTestId('node-flow:ops')).not.toBeInTheDocument());
    expect(screen.queryByTestId('node-step:1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('node-scenario:ops')).not.toBeInTheDocument();
  });

  it('点对象也能展开它的多跳簇（点哪个展开哪个）', async () => {
    const g = buildFlowGraph();
    graphData.nodes = g.nodes as any;
    graphData.edges = g.edges as any;
    renderGraph({ defaultCollapsed: true });
    await screen.findByTestId('node-订单');
    fireEvent.click(screen.getByTestId('node-订单'));
    await waitFor(() => expect(screen.getByTestId('node-step:1')).toBeInTheDocument());
    expect(screen.getByTestId('node-flow:ops')).toBeInTheDocument();
    // 订单展开后它自己不再挂「+N」；其余对象本来就没有明细，不受影响
    expect(screen.queryByText('+4')).not.toBeInTheDocument();
    expect(screen.getByText(/已展开 1\/3 个对象/)).toBeInTheDocument();
  });

  it('图例与节点类型显示中文业务名，不得回退成英文裸类型名', async () => {
    const g = buildFlowGraph();
    graphData.nodes = g.nodes as any;
    graphData.edges = g.edges as any;
    renderGraph({ defaultCollapsed: true });
    await screen.findByTestId('node-订单');

    expect(screen.getByRole('button', { name: /任务流/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /流程步骤/ })).toBeInTheDocument();
    expect(screen.queryByText('TaskFlow')).not.toBeInTheDocument();
    expect(screen.queryByText('FlowStep')).not.toBeInTheDocument();

    // 骨架收起导致当前不在画布上 → 图例必须如实置灰（不显示却看着是开的 = 静默少画）
    const flowLegend = screen.getByRole('button', { name: /任务流/ });
    expect(flowLegend).toHaveAttribute('data-off', 'collapsed');
    fireEvent.click(flowLegend);
    await waitFor(() => expect(screen.getByTestId('node-flow:ops')).toBeInTheDocument());
  });

  it('点图例显示这一类：只画该类型 + 连到对象必需的中间节点，不整颗簇炸开，也不隐藏其他类型', async () => {
    const g = buildFlowGraph();
    graphData.nodes = g.nodes as any;
    graphData.edges = g.edges as any;
    renderGraph({ defaultCollapsed: true });
    await screen.findByTestId('node-订单');

    fireEvent.click(screen.getByRole('button', { name: /任务流/ }));
    await waitFor(() => expect(screen.getByTestId('node-flow:ops')).toBeInTheDocument());
    // 中间节点必须补出来：否则任务流会变成没有边的孤立点（历史缺陷：命中 135 个节点却连成 0 条边）
    expect(screen.getByTestId('node-scenario:ops')).toBeInTheDocument();
    expect(screen.getByTestId('edge-e-flow-of')).toBeInTheDocument();
    // 流程步骤既不是这一类、也不是连到对象必需的中间节点 → 不跟着炸出来
    expect(screen.queryByTestId('node-step:1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('node-step:2')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /任务流/ })).toHaveAttribute('data-shown', 'true');
    // 其他类型保持原状：对象骨架与无归属节点都还在（不是点开一个其他的全隐藏）
    expect(screen.getByTestId('node-订单')).toBeInTheDocument();
    expect(screen.getByTestId('node-客户')).toBeInTheDocument();
    expect(screen.getByTestId('node-term:孤立')).toBeInTheDocument();

    // 再点一次 = 隐藏这一类（手动隐藏），其余类型仍不受影响
    fireEvent.click(screen.getByRole('button', { name: /任务流/ }));
    await waitFor(() => expect(screen.queryByTestId('node-flow:ops')).not.toBeInTheDocument());
    expect(screen.queryByTestId('node-scenario:ops')).not.toBeInTheDocument();
    expect(screen.getByTestId('node-订单')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /任务流/ })).toHaveAttribute('data-off', 'hidden');
  });
});

describe('骨架默认收起（看哪个选哪个）', () => {
  it('默认只画对象骨架并显式标出未展开项，点击对象展开/收起，工具栏可全部展开/收起', async () => {
    const big = buildSkeletonGraph();
    graphData.nodes = big.nodes as any;
    graphData.edges = big.edges as any;
    renderGraph();
    // 骨架：只有 4 个对象在画布上，叶子不渲染但计数徽标写明还有多少项
    await screen.findByTestId('node-订单');
    expect(screen.queryByTestId('node-metric:0')).not.toBeInTheDocument();
    expect(screen.getAllByText('+40')).toHaveLength(4);
    expect(screen.getByText(/渲染 4\/164 节点/)).toBeInTheDocument();
    expect(screen.getByText(/已展开 0\/4 个对象/)).toBeInTheDocument();

    // 点对象 = 展开它的明细
    fireEvent.click(screen.getByTestId('node-订单'));
    await waitFor(() => expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(40));
    expect(screen.getAllByText('+40')).toHaveLength(3);
    expect(screen.getByText(/已展开 1\/4 个对象/)).toBeInTheDocument();

    // 再点一次 = 收起
    fireEvent.click(screen.getByTestId('node-订单'));
    await waitFor(() => expect(screen.queryAllByTestId(/^node-metric:/)).toHaveLength(0));

    // 工具栏一键全展开 / 全收起
    fireEvent.click(screen.getByRole('button', { name: '全部展开' }));
    await waitFor(() => expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(160));
    expect(screen.getByText(/已展开 4\/4 个对象/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '全部收起' }));
    await waitFor(() => expect(screen.queryAllByTestId(/^node-metric:/)).toHaveLength(0));
  });

  it('小图不套骨架：没有足够叶子时保持全展开', async () => {
    graphData.nodes = ['订单', '客户', '商品'].map((name) => ({
      id: name, label: 'Object', properties: { label: name, object_key: name },
    })) as any;
    graphData.edges = [
      { id: 'order-customer', source: '订单', target: '客户', type: '属于', properties: { cardinality: 'N:1' } },
      { id: 'customer-product', source: '客户', target: '商品', type: '关注', properties: {} },
    ] as any;
    renderGraph();
    await screen.findByTestId('node-订单');
    expect(screen.queryByRole('button', { name: '全部展开' })).not.toBeInTheDocument();
    expect(screen.getByText(/3 节点 · 2 关系/)).toBeInTheDocument();
  });

  it('搜索结果图（无关系边）不套骨架：没有可收的叶子就全量渲染，不出「已展开 0/N」的假状态', async () => {
    const big = buildSkeletonGraph();
    graphData.nodes = big.nodes as any;
    graphData.edges = [] as any;
    renderGraph();
    await screen.findByTestId('node-订单');
    expect(screen.queryByRole('button', { name: '全部展开' })).not.toBeInTheDocument();
    expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(160);
    expect(screen.getByText(/164 节点 · 0 关系/)).toBeInTheDocument();
  });

  it('图例如实置灰未显示的类型：骨架收起 → 点击显示该类型 → 再点隐藏该类型', async () => {
    const big = buildSkeletonGraph();
    graphData.nodes = big.nodes as any;
    graphData.edges = big.edges as any;
    renderGraph();
    await screen.findByTestId('node-订单');

    const objectLegend = screen.getByRole('button', { name: /业务对象/ });
    const metricLegend = screen.getByRole('button', { name: /指标/ });
    // 对象在画布上 → 开启；指标被骨架收起 → 必须置灰关闭（不显示却看着是开的 = 静默少画）
    expect(objectLegend).toHaveAttribute('aria-pressed', 'true');
    expect(metricLegend).toHaveAttribute('aria-pressed', 'false');
    expect(metricLegend).toHaveAttribute('data-off', 'collapsed');
    expect(screen.queryByTestId('node-metric:0')).not.toBeInTheDocument();

    // 点击 → 显示该类型（不整颗簇展开：实测业务本体点「属性」等于全图炸开）
    fireEvent.click(metricLegend);
    await waitFor(() => expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(160));
    expect(metricLegend).toHaveAttribute('aria-pressed', 'true');
    expect(metricLegend).not.toHaveAttribute('data-off');
    expect(metricLegend).toHaveAttribute('data-shown', 'true');
    // 业务对象不受影响（点开一个不隐藏其他类型）
    expect(objectLegend).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('node-订单')).toBeInTheDocument();

    // 再点 → 隐藏这一类（手动隐藏，带删除线）
    fireEvent.click(metricLegend);
    await waitFor(() => expect(screen.queryAllByTestId(/^node-metric:/)).toHaveLength(0));
    expect(metricLegend).toHaveAttribute('data-off', 'hidden');
    expect(metricLegend).not.toHaveAttribute('data-shown');
    expect(objectLegend).toHaveAttribute('aria-pressed', 'true');
  });

  it('图例每个类型独立开关：点开一个只显示这一个，其余类型保持原状（不因点开一个而全隐藏）', async () => {
    const g = buildTwoTypeSkeletonGraph();
    graphData.nodes = g.nodes as any;
    graphData.edges = g.edges as any;
    renderGraph();
    await screen.findByTestId('node-订单');
    expect(screen.queryByTestId('node-metric:0')).not.toBeInTheDocument();
    expect(screen.queryByTestId('node-dimension:0')).not.toBeInTheDocument();

    // 点「指标」→ 只把指标显示出来；维度仍收起（不展开别的类型），对象骨架不受影响
    fireEvent.click(screen.getByRole('button', { name: /指标/ }));
    await waitFor(() => expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(160));
    expect(screen.queryByTestId('node-dimension:0')).not.toBeInTheDocument();
    expect(screen.getByTestId('node-订单')).toBeInTheDocument();

    // 再点「维度」→ 维度出现，且指标**仍在**（历史缺陷：点开一个其他的全隐藏）
    fireEvent.click(screen.getByRole('button', { name: /维度/ }));
    await waitFor(() => expect(screen.getAllByTestId(/^node-dimension:/)).toHaveLength(40));
    expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(160);
    expect(screen.getByText(/图例点开 2 类/)).toBeInTheDocument();

    // 再点「指标」→ 只隐藏指标，维度保持显示
    fireEvent.click(screen.getByRole('button', { name: /指标/ }));
    await waitFor(() => expect(screen.queryAllByTestId(/^node-metric:/)).toHaveLength(0));
    expect(screen.getAllByTestId(/^node-dimension:/)).toHaveLength(40);
  });

  it('全部展开压过图例手动隐藏：被隐藏的类型必须一起回来', async () => {
    const big = buildSkeletonGraph();
    graphData.nodes = big.nodes as any;
    graphData.edges = big.edges as any;
    renderGraph();
    await screen.findByTestId('node-订单');

    fireEvent.click(screen.getByRole('button', { name: '全部展开' }));
    await waitFor(() => expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(160));
    const metricLegend = screen.getByRole('button', { name: /指标/ });
    fireEvent.click(metricLegend);
    await waitFor(() => expect(screen.queryAllByTestId(/^node-metric:/)).toHaveLength(0));
    expect(metricLegend).toHaveAttribute('data-off', 'hidden');

    // 全部展开是权威动作：手动隐藏的类型也必须回来，否则点了按钮却展不开
    fireEvent.click(screen.getByRole('button', { name: '全部展开' }));
    await waitFor(() => expect(screen.getAllByTestId(/^node-metric:/)).toHaveLength(160));
    expect(screen.getByRole('button', { name: /指标/ })).not.toHaveAttribute('data-off');
  });

  it('全部收起压过 SPARQL 命中强制可见，并通知页面清掉高亮口径', async () => {
    const big = buildSkeletonGraph();
    graphData.nodes = big.nodes as any;
    graphData.edges = big.edges as any;
    const onClearHighlight = vi.fn();
    renderGraph({ highlightIds: new Set(['metric:0', 'metric:1']), onClearHighlight });
    await screen.findByTestId('node-订单');
    // 命中节点默认强制可见（查到了就必须画出来）
    expect(screen.getByTestId('node-metric:0')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '全部收起' }));
    await waitFor(() => expect(screen.queryByTestId('node-metric:0')).not.toBeInTheDocument());
    expect(onClearHighlight).toHaveBeenCalled();
  });
});
