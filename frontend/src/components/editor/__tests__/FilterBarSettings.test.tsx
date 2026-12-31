/**
 * 顶部筛选栏右侧属性面板：验证旋钮真实写回 filters.filterBar（净化后保留其它键）、
 * 参数改名不破坏对象默认值 {days:30}、显隐/排序只写 hiddenParams/paramOrder，
 * 以及 PropertyPanel 的 filterBar 分支挂载。
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import FilterBarSettings from '../FilterBarSettings';
import PropertyPanel from '../PropertyPanel';

const baseProps = () => ({
  filters: { pageHeader: { subtitle: '页头副标题' }, filterBar: { enabled: true, subtitle: '设备概览' } },
  onFiltersChange: vi.fn(),
  dashboardParams: [{ name: 'region', label: '区域', type: 'select', default: '', options: ['华东', '华南'] }] as any,
  pageParams: [{ name: 'time_window', label: '统计周期', type: 'date_range', default: { days: 30 } }] as any,
  allCharts: [{ chart_type: 'widget_select', config: { paramKey: 'site_code' } }],
  onParamsChange: vi.fn(),
  onOpenParamsManager: vi.fn(),
});

describe('FilterBarSettings 顶部筛选栏属性面板', () => {
  it('改背景色/对齐/按钮显隐写回 filters.filterBar 且保留原有键与说明', () => {
    const p = baseProps();
    const view = render(<FilterBarSettings {...p} />);

    fireEvent.change(screen.getByLabelText('筛选栏背景色'), { target: { value: '#123456' } });
    expect(p.onFiltersChange).toHaveBeenLastCalledWith(expect.objectContaining({
      filterBar: expect.objectContaining({ backgroundColor: '#123456', enabled: true, subtitle: '设备概览' }),
    }));

    fireEvent.click(screen.getByLabelText('显示查询按钮'));
    expect(p.onFiltersChange).toHaveBeenLastCalledWith(expect.objectContaining({
      filterBar: expect.objectContaining({ showQueryButton: false }),
    }));
    // autoApply 未开且查询按钮被关：面板显式告警（no-silent-degradation）
    view.rerender(<FilterBarSettings {...p} filters={p.onFiltersChange.mock.calls[1][0]} />);
    expect(screen.getByRole('alert').textContent).toContain('查询按钮已隐藏且未开启「自动查询」');
  });

  it('清空筛选栏说明显式写 subtitle 键（不再回退 pageHeader.subtitle）', () => {
    const p = baseProps();
    render(<FilterBarSettings {...p} />);
    fireEvent.click(screen.getByText('清空'));
    expect(p.onFiltersChange).toHaveBeenLastCalledWith(expect.objectContaining({
      filterBar: expect.objectContaining({ subtitle: '' }),
    }));
  });

  it('改参数显示名只改 label 不动 {days:30} 对象默认值；显隐与排序只写 hiddenParams/paramOrder', () => {
    const p = baseProps();
    render(<FilterBarSettings {...p} />);

    fireEvent.change(screen.getByLabelText('显示名 time_window'), { target: { value: '统计区间' } });
    expect(p.onParamsChange).toHaveBeenLastCalledWith({
      params: p.dashboardParams,
      page_params: [{ name: 'time_window', label: '统计区间', type: 'date_range', default: { days: 30 } }],
    });

    fireEvent.click(screen.getByLabelText('筛选栏显示 region'));
    expect(p.onFiltersChange).toHaveBeenLastCalledWith(expect.objectContaining({
      filterBar: expect.objectContaining({ hiddenParams: ['region'] }),
    }));

    fireEvent.click(screen.getByLabelText('下移 region'));
    expect(p.onFiltersChange).toHaveBeenLastCalledWith(expect.objectContaining({
      filterBar: expect.objectContaining({ paramOrder: ['time_window', 'region'] }),
    }));

    // 已驱动参数不重复出现在顶部候选
    expect(screen.queryByLabelText('显示名 site_code')).toBeNull();
  });

  it('控件统一宽度清空后写回不带 controlWidth 键（回默认宽）', () => {
    const p = baseProps();
    p.filters.filterBar = { enabled: true, controlWidth: 220 } as any;
    render(<FilterBarSettings {...p} />);
    fireEvent.change(screen.getByLabelText('控件统一宽度'), { target: { value: '' } });
    const calls = p.onFiltersChange.mock.calls;
    const last = calls[calls.length - 1][0];
    expect('controlWidth' in last.filterBar).toBe(false);
  });

  it('PropertyPanel 在 selectedElementType=filterBar 时渲染顶部筛选栏标题与设置面板、隐藏无关页签', () => {
    const p = baseProps();
    render(<PropertyPanel
      isOpen onClose={() => {}} selectedChart={null} selectedElementType="filterBar"
      canvasSize={{ width: 1920, height: 1080 }} setCanvasSize={() => {}} canvasBgColor="" setCanvasBgColor={() => {}}
      gridSize={20} setGridSize={() => {}} scale={1} setScale={() => {}} allCharts={[]}
      isNewChart={() => false} onPropertyChange={() => {}} onPositionChange={() => {}}
      onWidgetConfigChange={() => {}} onDelete={() => {}} onChartConfig={() => {}}
      tab="appearance" onTab={() => {}}
      filters={p.filters} onFiltersChange={p.onFiltersChange}
      dashboardParams={p.dashboardParams} pageParams={p.pageParams} />);
    expect(screen.getByText('顶部筛选栏')).toBeInTheDocument();
    expect(screen.getByTestId('filter-bar-settings')).toBeInTheDocument();
    expect(screen.queryByRole('tab')).toBeNull();
    expect(screen.queryByRole('button', { name: '删除图表' })).toBeNull();
  });
});
