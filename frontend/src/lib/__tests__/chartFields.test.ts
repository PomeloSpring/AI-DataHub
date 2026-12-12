import { describe, expect, it } from 'vitest';
import { inferChartFields, isTimeAxisChartType, isTimeColumn } from '../chartFields';

// 现网缺陷基线：各对象累计数量（时间横轴、对象为分组），15 行 = 3 个时间点 × 5 个对象。
// 旧推断按"基数最大的字符串列"把对象放 X、时间放分组，时序折线图画出来正好是反的。
const TIMES = ['2024-12-31', '2025-12-31', '2026-12-03'];
const OBJECTS = ['用户', '企业', '案例', '订单', '设备'];
const rowsTimeFirst = TIMES.flatMap(t => OBJECTS.map((o, i) => ({ 时间: t, 对象: o, 累计数量: (i + 1) * 1000 })));
const rowsObjectFirst = rowsTimeFirst.map(r => ({ 对象: r.对象, 累计数量: r.累计数量, 时间: r.时间 }));

describe('isTimeColumn', () => {
  it('识别常见日期/时间/时间戳取值', () => {
    expect(isTimeColumn(['2024-01-01', '2024-01-02'])).toBe(true);
    expect(isTimeColumn(['2024-01-01 10:00:00', '2024-01-02 12:00:00'])).toBe(true);
    expect(isTimeColumn(['2024/01/01', '2024/01/02'])).toBe(true);
    expect(isTimeColumn(['1704067200', '1704153600'])).toBe(true);
    expect(isTimeColumn(['用户', '企业'])).toBe(false);
  });
});

describe('isTimeAxisChartType', () => {
  it('时序/趋势族需要时间轴，普通分类图型不需要', () => {
    for (const t of ['timeseries_line', 'timeseries_bar', 'timeseries_area', 'line', 'area', 'bar_race']) {
      expect(isTimeAxisChartType(t)).toBe(true);
    }
    for (const t of ['bar', 'pie', 'radar', undefined]) expect(isTimeAxisChartType(t)).toBe(false);
  });
});

describe('inferChartFields', () => {
  it('时序图：时间列必须当 X，对象当分组（回归现网画反的缺陷）', () => {
    for (const rows of [rowsTimeFirst, rowsObjectFirst]) {
      const m = inferChartFields(['时间', '对象', '累计数量'], rows, 'timeseries_line');
      expect(m.xCol).toBe('时间');
      expect(m.groupCol).toBe('对象');
      expect(m.yCol).toBe('累计数量');
    }
  });

  it('line/area 同口径：有可识别时间列时时间上 X', () => {
    for (const type of ['line', 'area']) {
      expect(inferChartFields(['对象', '累计数量', '时间'], rowsObjectFirst, type).xCol).toBe('时间');
    }
  });

  it('非时序图型保持原口径：基数最大的字符串列当分类轴', () => {
    const m = inferChartFields(['时间', '对象', '累计数量'], rowsTimeFirst, 'bar');
    expect(m.xCol).toBe('对象');
    expect(m.groupCol).toBe('时间');
  });

  it('服务端字段提示优先于值形态识别（列名是时间但取值不规范时不再猜错）', () => {
    const rows = OBJECTS.map((o, i) => ({ 统计期: `第${i + 1}期`, 对象: o, 数量: i + 1 }));
    const m = inferChartFields(['统计期', '对象', '数量'], rows, 'timeseries_line', { timeCol: '统计期' });
    expect(m.xCol).toBe('统计期');
    expect(m.groupCol).toBe('对象');
  });

  it('提示指向不存在的列时忽略，回退到原有推断', () => {
    const m = inferChartFields(['对象', '累计数量'], [
      { 对象: '用户', 累计数量: 1 }, { 对象: '企业', 累计数量: 2 },
    ], 'bar', { timeCol: '不存在的时间列' });
    expect(m.xCol).toBe('对象');
    expect(m.groupCol).toBe('');
  });

  it('每行都不同的字符串列不当分组（分组没有可比性）', () => {
    const rows = [
      { 名称: 'A', 值: 1 }, { 名称: 'B', 值: 2 }, { 名称: 'C', 值: 3 },
    ];
    expect(inferChartFields(['名称', '值'], rows, 'bar').groupCol).toBe('');
  });
});
