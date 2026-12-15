import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ChartPicker, { drillConditions, drillRowsOf, drillValueText, restoreDrillRow } from '../ChartPicker';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { toast } from '@/lib/toast';

// 点击 datum 由用例注入（mock 工厂里不能直接引用外部变量，走 hoisted）
const drillState = vi.hoisted(() => ({ datum: null as any }));

// 图表引擎/主题依赖不进本用例：只断言 ChartPicker 收到点击后生成的**下钻问题**。
vi.mock('../DashboardChart', () => ({
  default: (props: any) => (
    <button type="button" data-testid="drill-trigger" onClick={() => props.onDrill?.(drillState.datum)}>
      drill
    </button>
  ),
  ChartIcon: () => null,
  CHART_TYPES: [
    { value: 'bar', label: '柱状图', icon: 'BarChart3', category: 'basic' },
    { value: 'line', label: '折线图', icon: 'LineChart', category: 'basic' },
  ],
  CHART_TYPE_CATEGORIES: [{ key: 'basic', label: '基础' }],
  chartTypeLabel: (v: string) => v,
  chartCategoryLabel: (k: string) => k,
}));
vi.mock('../MapHeatmap', () => ({ default: () => null, detectGeoColumns: () => ({ nameMatched: false }) }));
vi.mock('../SqlCard', () => ({ default: () => null }));
vi.mock('html2canvas', () => ({ default: vi.fn() }));
vi.mock('xlsx', () => ({ utils: {} }));
vi.mock('@/hooks/useVisLibrary', () => ({ useVisLibrary: vi.fn() }));
vi.mock('@/lib/toast', () => ({
  toast: { error: vi.fn(), warning: vi.fn(), success: vi.fn(), info: vi.fn() },
}));

const columns = ['时间', '对象', '累计使用人数'];
const rows = [
  { 时间: '2026-01', 对象: '用户', 累计使用人数: 100 },
  { 时间: '2026-02', 对象: '用户', 累计使用人数: 120 },
  { 时间: '2026-01', 对象: '企业', 累计使用人数: 50 },
];
const data = { columns, rows };

beforeEach(() => {
  vi.mocked(useVisLibrary).mockReturnValue(
    { items: [], loading: false, error: null, loaded: true, refresh: vi.fn() } as any);
  drillState.datum = null;
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('下钻取值：值文本永不渲染成 [object Object]', () => {
  it('对象/数组值给可读 JSON，而不是 [object Object]', () => {
    expect(drillValueText({ a: 1 })).toBe('{"a":1}');
    expect(drillValueText([1, 2])).toBe('[1,2]');
    expect(drillValueText({})).toBeNull();
    expect(drillValueText([])).toBeNull();
  });

  it('0 / false 不被洗成空（数值 0 是真值，不是「没数据」）', () => {
    expect(drillValueText(0)).toBe('0');
    expect(drillValueText(false)).toBe('false');
    expect(drillValueText(null)).toBeNull();
    expect(drillValueText(undefined)).toBeNull();
    expect(drillValueText('   ')).toBeNull();
  });
});

describe('下钻取值：G2 datum 归一', () => {
  it('datum 是数组（线/面积整条 mark）时按行数组处理，不再按下标取键', () => {
    const datum = [rows[0], rows[1]];
    expect(drillRowsOf(datum, columns, rows)).toHaveLength(2);
  });

  it('单条对象 datum 原样保留', () => {
    expect(drillRowsOf(rows[0], columns, rows)).toEqual([rows[0]]);
  });

  it('非对象 datum（null/字符串/数字）不产生任何行', () => {
    expect(drillRowsOf(null, columns, rows)).toEqual([]);
    expect(drillRowsOf('x', columns, rows)).toEqual([]);
    expect(drillRowsOf(3, columns, rows)).toEqual([]);
  });

  it('中转字段（饼/漏斗等把列名改写成 name/value）按值还原原始行', () => {
    const restored = restoreDrillRow({ name: '用户', value: 100 }, columns, rows);
    expect(restored).toEqual(rows[0]);
  });

  it('按值还原歧义时不猜（多行同值 → 不认）', () => {
    const dup = [
      { 对象: '用户', 累计使用人数: 100 },
      { 对象: '用户', 累计使用人数: 100 },
    ];
    expect(restoreDrillRow({ name: '用户', value: 100 }, ['对象', '累计使用人数'], dup)).toBeNull();
  });
});

describe('下钻取值：条件列选择', () => {
  it('只取被点到的这些行取值相同的维度列（不猜用户点了哪个点）', () => {
    const conds = drillConditions([rows[0], rows[1]], ['时间', '对象', '累计使用人数']);
    expect(conds).toEqual(['对象=用户']);   // 时间两行不同 → 不当条件
  });

  it('单行点击时 X 列进条件', () => {
    expect(drillConditions([rows[0]], ['时间', '对象'])).toEqual(['时间=2026-01', '对象=用户']);
  });

  it('内部键（_ 前缀）与取不到值的列不进条件', () => {
    expect(drillConditions([{ ...rows[0], _cap: 1 }], ['_cap', '时间'])).toEqual(['时间=2026-01']);
  });
});

describe('图上下钻：生成的下钻问题', () => {
  const renderPicker = (onDrill: (q: string) => void) =>
    render(<ChartPicker data={data} onDrill={onDrill} />);

  it('数组 datum 不再产出「0=[object Object] 且 1=[object Object]」', () => {
    const onDrill = vi.fn();
    renderPicker(onDrill);
    drillState.datum = [rows[0], rows[1]];
    fireEvent.click(screen.getByTestId('drill-trigger'));

    expect(onDrill).toHaveBeenCalledTimes(1);
    const q = onDrill.mock.calls[0][0] as string;
    expect(q).not.toContain('[object Object]');
    expect(q).not.toMatch(/(^|[\s且])0=/);
    expect(q).toContain('累计使用人数');   // 拆解目标取实际渲染的 Y 列
    expect(q).toContain('对象=用户');      // 被点到的这组行取值一致的维度
  });

  it('单条 datum 生成带 X 条件的下钻问题', () => {
    const onDrill = vi.fn();
    renderPicker(onDrill);
    drillState.datum = rows[2];
    fireEvent.click(screen.getByTestId('drill-trigger'));

    const q = onDrill.mock.calls[0][0] as string;
    expect(q).not.toContain('[object Object]');
    expect(q).toContain('累计使用人数');
    expect(q).toContain('企业');
  });

  it('取不到任何可读维度值：显式提示 + 不带条件的下钻问题（不编造条件）', () => {
    const onDrill = vi.fn();
    renderPicker(onDrill);
    drillState.datum = [{ 未知键: { a: 1 } }];
    fireEvent.click(screen.getByTestId('drill-trigger'));

    expect(onDrill).toHaveBeenCalledTimes(1);
    const q = onDrill.mock.calls[0][0] as string;
    expect(q).not.toContain('[object Object]');
    expect(q).toContain('下钻分析');
    expect(q).toContain('累计使用人数');
    expect(vi.mocked(toast.warning)).toHaveBeenCalled();
  });

  it('没拿到任何行：显式报错，不拿空条件的问题糊过去', () => {
    const onDrill = vi.fn();
    renderPicker(onDrill);
    drillState.datum = null;
    fireEvent.click(screen.getByTestId('drill-trigger'));

    expect(onDrill).not.toHaveBeenCalled();
    expect(vi.mocked(toast.error)).toHaveBeenCalled();
  });
});
