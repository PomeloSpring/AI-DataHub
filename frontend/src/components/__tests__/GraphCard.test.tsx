/**
 * GraphCard（Chat ```graph 围栏的关系图谱卡片）全屏查看口径：
 *
 * 1. 有节点才给全屏入口——空图点开只能看到空画布，按钮就是死开关；
 * 2. 全屏层必须 portal 到 `document.body`：Chat 消息容器可能带 transform，
 *    `fixed` 留在原父级会失效（与 MermaidBlock 同口径）；
 * 3. 全屏期间**卸载卡片内画布**：两个 ReactFlow 实例会各渲染一份节点与同名 SVG marker；
 * 4. ESC / 「收起」都能退出，退出后必须恢复页面滚动。
 */
import { cleanup, fireEvent, render, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

// 字模库走 hook 拉接口：这里只验交互，直接回落内置默认
vi.mock('@/lib/visStyle', () => ({
  useVisConfig: (_code: string, fallback: any) => fallback,
}));

// jsdom 没有布局尺寸，ReactFlow 真身量不出画布；这里只保留「挂了几份画布、几节点几边」
vi.mock('@xyflow/react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@xyflow/react')>();
  return {
    ...actual,
    Background: () => null,
    Handle: ({ type }: any) => <i data-testid={`handle-${type}`} />,
    ReactFlow: ({ nodes, edges, children }: any) => (
      <div data-testid="rf-canvas" data-nodes={nodes.length} data-edges={edges.length}>{children}</div>
    ),
  };
});

import GraphCard from '../GraphCard';

const NODES = [
  { id: 'equipment', label: 'Equipment 设备', type: 'Object' },
  { id: 'workorder', label: 'WorkOrder 维修工单', type: 'Object' },
];
const EDGES = [{ source: 'equipment', target: 'workorder', label: '维修工单 1:N' }];

const fullscreenLayer = () => document.body.querySelector('.fixed.inset-0') as HTMLElement | null;

afterEach(cleanup);

describe('GraphCard 图谱卡片全屏查看', () => {
  it('有节点时常驻全屏按钮；空图不给全屏入口也不渲染画布', () => {
    const { rerender } = render(<GraphCard title="设备域本体图" nodes={NODES} edges={EDGES} />);
    expect(within(document.body).getByLabelText('展开全屏查看')).toBeInTheDocument();
    expect(document.querySelectorAll('[data-testid="rf-canvas"]')).toHaveLength(1);

    rerender(<GraphCard title="设备域本体图" nodes={[]} edges={[]} />);
    expect(within(document.body).queryByLabelText('展开全屏查看')).not.toBeInTheDocument();
    expect(document.querySelectorAll('[data-testid="rf-canvas"]')).toHaveLength(0);
    expect(within(document.body).getByText('暂无图数据')).toBeInTheDocument();
  });

  it('全屏层挂到 document.body，卡片内画布同时卸载（只剩一份画布）', () => {
    render(<GraphCard title="设备域本体图" nodes={NODES} edges={EDGES} />);
    fireEvent.click(within(document.body).getByLabelText('展开全屏查看'));

    const layer = fullscreenLayer();
    expect(layer).not.toBeNull();
    expect(within(layer!).getByText('设备域本体图')).toBeInTheDocument();
    expect(within(layer!).getByLabelText('收起')).toBeInTheDocument();
    expect(document.body.style.overflow).toBe('hidden');

    const canvases = document.querySelectorAll('[data-testid="rf-canvas"]');
    expect(canvases).toHaveLength(1);
    expect(canvases[0].closest('.fixed.inset-0')).toBe(layer);
    expect(canvases[0]).toHaveAttribute('data-nodes', '2');
    expect(canvases[0]).toHaveAttribute('data-edges', '1');
  });

  it('ESC 收起并恢复页面滚动，画布回到卡片内', () => {
    render(<GraphCard title="设备域本体图" nodes={NODES} edges={EDGES} />);
    fireEvent.click(within(document.body).getByLabelText('展开全屏查看'));

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(fullscreenLayer()).toBeNull();
    expect(document.body.style.overflow).toBe('');
    expect(document.querySelectorAll('[data-testid="rf-canvas"]')).toHaveLength(1);
  });

  it('全屏层里的「收起」按钮同样能退出', () => {
    render(<GraphCard title="设备域本体图" nodes={NODES} edges={EDGES} />);
    fireEvent.click(within(document.body).getByLabelText('展开全屏查看'));

    fireEvent.click(within(fullscreenLayer()!).getByLabelText('收起'));
    expect(fullscreenLayer()).toBeNull();
    expect(document.body.style.overflow).toBe('');
  });
});
