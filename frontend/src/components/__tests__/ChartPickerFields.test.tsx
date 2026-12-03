import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ChartPicker from '../ChartPicker';
import { useVisLibrary } from '@/hooks/useVisLibrary';

// 图表引擎/主题依赖不进本用例：只断言 ChartPicker 交给 DashboardChart 的**字段映射**。
vi.mock('../DashboardChart', () => ({
  default: (props: any) => (
    <div data-testid="chart"
      data-config={JSON.stringify(props.config || {})}
      data-visual={JSON.stringify(props.visual || {})} />
  ),
  ChartIcon: () => null,
  CHART_TYPES: [
    { value: 'line', label: '折线图', icon: 'LineChart', category: 'basic' },
    { value: 'bar', label: '柱状图', icon: 'BarChart3', category: 'basic' },
    { value: 'timeseries_line', label: '时序折线图', icon: 'LineChart', category: 'timeseries' },
  ],
  CHART_TYPE_CATEGORIES: [{ key: 'basic', label: '基础' }, { key: 'timeseries', label: '时序' }],
  chartTypeLabel: (v: string) => ({ line: '折线图', bar: '柱状图', timeseries_line: '时序折线图' } as Record<string, string>)[v] || v,
  chartCategoryLabel: (k: string) => ({ basic: '基础', timeseries: '时序' } as Record<string, string>)[k] || k,
}));
vi.mock('../MapHeatmap', () => ({ default: () => null, detectGeoColumns: () => ({ nameMatched: false }) }));
vi.mock('../SqlCard', () => ({ default: () => null }));
vi.mock('html2canvas', () => ({ default: vi.fn() }));
vi.mock('xlsx', () => ({ utils: {} }));
vi.mock('@/hooks/useVisLibrary', () => ({ useVisLibrary: vi.fn() }));

// 现网基线：各对象累计数量（时间横轴、对象为分组），15 行 = 3 时间点 × 5 对象
const TIMES = ['2024-12-31', '2025-12-31', '2026-12-03'];
const OBJECTS = ['用户', '企业', '案例', '订单', '设备'];
const rows = TIMES.flatMap(t => OBJECTS.map((o, i) => ({ 对象: o, 累计数量: (i + 1) * 1000, 时间: t })));
const data = { columns: ['对象', '累计数量', '时间'], rows };

function chartConfig() {
  return JSON.parse(screen.getByTestId('chart').getAttribute('data-config') || '{}');
}

afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('Chat 图表字段映射', () => {
  it('时序折线图：时间列上 X，对象作为分组（不再按基数最大选 X）', async () => {
    vi.mocked(useVisLibrary).mockReturnValue({ items: [], loading: false, error: null, loaded: true, refresh: vi.fn() } as any);
    render(<ChartPicker data={data} defaultType="timeseries_line" />);
    await waitFor(() => {
      const cfg = chartConfig();
      expect(cfg.xCol).toBe('时间');
      expect(cfg.yCol).toBe('累计数量');
      expect(cfg.groupCol).toBe('对象');
    });
  });

  it('服务端字段提示优先：取值不像日期的时间列也放到 X 轴', async () => {
    vi.mocked(useVisLibrary).mockReturnValue({ items: [], loading: false, error: null, loaded: true, refresh: vi.fn() } as any);
    const periodRows = OBJECTS.map((o, i) => ({ 统计期: `第${i + 1}期`, 对象: o, 累计数量: i + 1 }));
    render(
      <ChartPicker
        data={{ columns: ['统计期', '对象', '累计数量'], rows: periodRows }}
        defaultType="timeseries_line"
        fieldHints={{ timeCol: '统计期' }}
      />,
    );
    await waitFor(() => {
      const cfg = chartConfig();
      expect(cfg.xCol).toBe('统计期');
      expect(cfg.groupCol).toBe('对象');
    });
  });
});
