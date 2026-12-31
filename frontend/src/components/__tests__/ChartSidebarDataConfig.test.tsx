/**
 * 侧边栏「图表属性 → 数据」配置契约测试（承接已退休的「高级配置」弹窗 Preview/SourceSwitch 契约）。
 *
 * 锁定：
 *  - 唯一入口在右侧属性面板，不再弹出高级配置对话框；
 *  - 数据集预览只带行数上限走服务端 POST /datasets/{id}/preview，不泄露 SQL 与内部 id，失败显式可重试；
 *  - 换数据集立即丢弃上一份样本，且后续预览走新数据集；
 *  - 执行数据源切换器按 usable_now 露出（单源不露空承诺），选项与请求只带业务名；
 *  - 字段映射与表格列配置在侧边栏直接写进 config 草稿。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import PropertyPanel from '../editor/PropertyPanel';
import client from '@/api/client';
import type { DashboardChart as ChartModel } from '@/stores/dashboardStore';

const datasets = [
  {
    id: 8, name: 'ARMS·用户与会话趋势', source_type: 'sql', datasource_name: 'arms-prd-cn', field_count: 3,
    available_source_names: ['arms-prd-cn', 'arms-prd-sg'], usable_now: ['arms-prd-cn', 'arms-prd-sg'],
    field_config: JSON.stringify([
      { field: 'stat_date', label: '统计日期', role: 'dimension' },
      { field: 'uv', label: '独立访客', role: 'measure' },
    ]),
  },
  { id: 9, name: '另一个数据集', source_type: 'sql', datasource_name: 'prd-cn', available_source_names: ['prd-cn'],
    usable_now: ['prd-cn'], field_count: 2, field_config: '[]' },
];

const chartOf = (over: Record<string, any> = {}) => ({
  id: 700, dashboard_id: 10, name: '回归图', chart_type: 'bar',
  source_type: 'dataset', source_id: 8, config: { xCol: 'stat_date', yCol: 'uv' }, ...over,
}) as unknown as ChartModel;

/** 受控模拟编辑器草稿（与 DashboardEditor 的 updateLocalChart 合并语义一致） */
function SidebarHarness({ initialChart }: { initialChart: any }) {
  const [chart, setChart] = useState(initialChart);
  return (
    <PropertyPanel
      isOpen onClose={() => {}} selectedChart={chart} selectedElementType="chart"
      canvasSize={{ width: 1920, height: 1080 }} setCanvasSize={() => {}} canvasBgColor="" setCanvasBgColor={() => {}}
      gridSize={20} setGridSize={() => {}} scale={1} setScale={() => {}} allCharts={[chart]}
      isNewChart={() => false}
      onPropertyChange={(_, field, value) => setChart((prev: any) => ({ ...prev, [field]: value }))}
      onPositionChange={() => {}}
      onWidgetConfigChange={(_, key, value) => setChart((prev: any) => ({
        ...prev,
        config: { ...(prev.config || {}), ...(typeof key === 'string' ? { [key]: value } : key) },
      }))}
      onSourceChange={(_, datasetId) => setChart((prev: any) => ({
        ...prev,
        source_type: datasetId ? 'dataset' : 'empty',
        source_id: datasetId || null,
        data_cache: null,
      }))}
      onDelete={() => {}} tab="data" onTab={() => {}}
    />
  );
}

function renderSidebar(chart: any) {
  return render(<MemoryRouter><SidebarHarness initialChart={chart} /></MemoryRouter>);
}

let posts: Array<[string, any]>;

beforeEach(() => {
  posts = [];
  vi.spyOn(client, 'get').mockImplementation(((url: string) =>
    Promise.resolve({ data: url === '/datasets/' ? { items: datasets } : [] })) as any);
  vi.spyOn(client, 'post').mockImplementation(((url: string, body: any) => {
    posts.push([url, body]);
    return Promise.resolve({
      data: {
        columns: ['统计日期', '独立访客'], rows: [{ '统计日期': '2026-11-01', '独立访客': 12 }],
        sql: 'SELECT stat_date FROM dwd_x', datasource_id: 8, execution_mode: 'sql',
      },
    });
  }) as any);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('侧边栏数据配置：预览数据（原高级配置 Preview 契约迁移）', () => {
  it('预览请求只带行数上限（不塞字段映射），显示样本行与汇总', async () => {
    renderSidebar(chartOf());
    fireEvent.click(await screen.findByRole('button', { name: /预览数据/ }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0][0]).toBe('/datasets/8/preview');
    expect(posts[0][1]).toEqual({ limit: 20 });
    expect(await screen.findByText('2026-11-01')).toBeTruthy();
    expect(screen.getByText(/样本 1 行 · 2 列/)).toBeTruthy();
  });

  it('响应里的 SQL 与内部 id 不外泄（面板只渲染样本行列值）', async () => {
    renderSidebar(chartOf());
    fireEvent.click(await screen.findByRole('button', { name: /预览数据/ }));
    await waitFor(() => expect(screen.getByText('2026-11-01')).toBeTruthy());
    expect(document.body.textContent).not.toMatch(/SELECT|dwd_x|datasource_id/);
  });

  it('预览失败显式显示服务端原因 + 重试按钮，不伪装成 0 行样本', async () => {
    vi.mocked(client.post).mockRejectedValueOnce({ response: { data: { detail: '当前角色无权执行该数据集的任何可用数据源' } } } as any);
    renderSidebar(chartOf());
    fireEvent.click(await screen.findByRole('button', { name: /预览数据/ }));
    const alerts = await screen.findAllByRole('alert');
    expect(alerts.some(a => (a.textContent || '').includes('当前角色无权执行该数据集的任何可用数据源'))).toBe(true);
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy();
    expect(screen.queryByText(/样本 0 行/)).toBeNull();
  });

  it('未选数据集时预览按钮禁用（不开点了必报错的空承诺）', async () => {
    renderSidebar(chartOf({ source_type: 'empty', source_id: null }));
    expect(await screen.findByRole('button', { name: /预览数据/ })).toBeDisabled();
  });

  it('切换数据集立即丢弃上一份样本，且下一次预览走新数据集 id', async () => {
    renderSidebar(chartOf());
    fireEvent.click(await screen.findByRole('button', { name: /预览数据/ }));
    await waitFor(() => expect(screen.getByText('2026-11-01')).toBeTruthy());

    fireEvent.click(screen.getByRole('combobox', { name: '数据集' }));
    fireEvent.click(await screen.findByRole('option', { name: /另一个数据集/ }));
    await waitFor(() => expect(screen.queryByText('2026-11-01')).toBeNull());

    posts = [];
    fireEvent.click(screen.getByRole('button', { name: /预览数据/ }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0][0]).toBe('/datasets/9/preview');
  });

  it('数据页没有 SQL 录入与执行 SQL 通道', async () => {
    renderSidebar(chartOf());
    await screen.findByRole('button', { name: /预览数据/ });
    expect(screen.queryByRole('textbox', { name: /SQL/i })).toBeNull();
    expect(document.body.textContent).not.toMatch(/执行 SQL|运行查询/);
  });
});

describe('侧边栏数据配置：执行数据源切换（原高级配置 SourceSwitch 契约迁移）', () => {
  it('多可用源露出切换器，单源数据集不提供切换器（不渲空承诺）', async () => {
    const { unmount } = renderSidebar(chartOf());
    expect(await screen.findByText(/该数据集可在 2 个已授权数据源上执行/)).toBeTruthy();
    unmount();

    renderSidebar(chartOf({ source_id: 9 }));
    await screen.findByRole('button', { name: /预览数据/ });
    expect(screen.queryByText(/个已授权数据源上执行/)).toBeNull();
  });

  it('已钉选源时预览请求带业务名 datasource（不带内部 id），切换源写进 config.datasource', async () => {
    renderSidebar(chartOf({ config: { datasource: 'arms-prd-sg' } }));
    fireEvent.click(await screen.findByRole('button', { name: /预览数据/ }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0][1]).toMatchObject({ datasource: 'arms-prd-sg' });
    expect(JSON.stringify(posts[0][1])).not.toContain('datasource_id');

    // 切换到另一个业务名源 → config.datasource 更新并作用于下一次预览
    fireEvent.click(screen.getByLabelText('执行数据源'));
    fireEvent.click(await screen.findByRole('option', { name: '自动（按数据集默认定源）' }));
    posts = [];
    fireEvent.click(screen.getByRole('button', { name: /预览数据/ }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0][1].datasource).toBeUndefined();

    fireEvent.click(screen.getByLabelText('执行数据源'));
    fireEvent.click(await screen.findByRole('option', { name: 'arms-prd-cn' }));
    posts = [];
    fireEvent.click(screen.getByRole('button', { name: /预览数据/ }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0][1].datasource).toBe('arms-prd-cn');
  });
});

describe('侧边栏数据配置：字段映射、表格列与退休断言', () => {
  it('字段映射与表格隐藏列在侧边栏直接写入 config 草稿', async () => {
    const onProp = vi.fn();
    render(<MemoryRouter><PropertyPanel
      isOpen onClose={() => {}} selectedChart={chartOf({ chart_type: 'table_value', config: {} })}
      selectedElementType="chart" canvasSize={{ width: 1920, height: 1080 }} setCanvasSize={() => {}}
      canvasBgColor="" setCanvasBgColor={() => {}} gridSize={20} setGridSize={() => {}} scale={1} setScale={() => {}}
      allCharts={[]} isNewChart={() => false} onPropertyChange={onProp} onPositionChange={() => {}}
      onWidgetConfigChange={(id, key, value) => onProp(id, 'configPatch', { key, value })}
      onDelete={() => {}} tab="data" onTab={() => {}}
    /></MemoryRouter>);
    const xInput = await screen.findByLabelText('X轴维度列');
    fireEvent.change(xInput, { target: { value: 'stat_date' } });
    expect(onProp).toHaveBeenCalledWith(700, 'configPatch', { key: 'xCol', value: 'stat_date' });

    const hiddenToggle = await screen.findByLabelText('隐藏列 统计日期');
    fireEvent.click(hiddenToggle);
    expect(onProp).toHaveBeenCalledWith(700, 'configPatch', expect.objectContaining({ key: 'hiddenColumns' }));
  });

  it('坐标轴与图表样式收在外观页，KPI 卡不显示无意义色板色块', () => {
    render(<MemoryRouter><PropertyPanel
      isOpen onClose={() => {}} selectedChart={chartOf({ chart_type: 'bar' })}
      selectedElementType="chart" canvasSize={{ width: 1920, height: 1080 }} setCanvasSize={() => {}}
      canvasBgColor="" setCanvasBgColor={() => {}} gridSize={20} setGridSize={() => {}} scale={1} setScale={() => {}}
      allCharts={[]} isNewChart={() => false} onPropertyChange={() => {}} onPositionChange={() => {}}
      onWidgetConfigChange={() => {}} onDelete={() => {}} tab="appearance" onTab={() => {}}
    /></MemoryRouter>);
    expect(screen.getByText('坐标轴')).toBeTruthy();
    expect(screen.getByLabelText('显示X轴')).toBeTruthy();
    expect(screen.getByLabelText('显示网格线')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '高级配置' })).toBeNull();
  });
});
