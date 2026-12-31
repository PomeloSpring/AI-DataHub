/**
 * B1 展示层 label_map 映射契约：
 * - 只改显示层（x 轴刻度/图例/表值表头与字符串单元格/链接显示文本）；
 * - 数值 1 不被枚举标签污染，y 轴刻度不动，datum/row 与下钻参数原值不变。
 */
import { describe, expect, it, vi, afterEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import DashboardChart, {
  applyLabelMapToG2Spec, mapDisplayText, normalizeLabelMap,
} from '../DashboardChart';

describe('label_map 展示层映射', () => {
  afterEach(() => { vi.restoreAllMocks(); });

  it('normalizeLabelMap 兼容 JSON 字符串；无 columns/values 回 null', () => {
    expect(normalizeLabelMap('{"columns":{"订单数":"Orders"}}')).toEqual({ columns: { 订单数: 'Orders' }, values: undefined });
    expect(normalizeLabelMap('bad')).toBeNull();
    expect(normalizeLabelMap({ foo: 1 })).toBeNull();
  });

  it('mapDisplayText 只映射字符串值：数字 1 不变 "Enabled"，字符串 "1" 映射', () => {
    const lm = { columns: { 订单数: 'Orders' }, values: { '1': 'Enabled', '启用': 'Active' } };
    expect(mapDisplayText(1, lm)).toBe('1');
    expect(mapDisplayText('1', lm)).toBe('Enabled');
    expect(mapDisplayText('启用', lm)).toBe('Active');
    expect(mapDisplayText('未配置', lm)).toBe('未配置');
    expect(mapDisplayText(null, lm)).toBe('');
  });

  it('applyLabelMapToG2Spec 只包 x 轴与图例（含 children 递归）并链式执行原 formatter，不动 y 轴与原 spec', () => {
    const spec = {
      type: 'interval',
      data: [{ region: '华东', status: '1', cnt: 1 }],
      axis: { x: { labelFormatter: (v: string) => `[${v}]` }, y: { labelFormatter: (v: any) => `Y${v}` } },
      legend: { color: { labelFormatter: (v: string) => `L:${v}` } },
      children: [{ axis: { x: {} } }],
    };
    const snapshot = JSON.parse(JSON.stringify(spec, (_, v) => (typeof v === 'function' ? 'FN' : v)));
    const lm = { columns: { 华东: 'East' }, values: { '1': 'Enabled' } };
    const next = applyLabelMapToG2Spec(spec, lm);
    expect(next).not.toBe(spec);
    expect(next.axis.x.labelFormatter('华东')).toBe('[East]');
    expect(next.axis.x.labelFormatter('未翻译')).toBe('[未翻译]');
    expect(next.axis.y.labelFormatter(1)).toBe('Y1');
    expect(next.legend.color.labelFormatter('1')).toBe('L:Enabled');
    expect(next.children[0].axis.x.labelFormatter('华东')).toBe('East');
    // 入参未被改写（labelFormatter 仍为原函数）
    expect(spec.axis.x.labelFormatter('华东')).toBe('[华东]');
    expect(JSON.parse(JSON.stringify(spec, (_, v) => (typeof v === 'function' ? 'FN' : v)))).toEqual(snapshot);
    // 空 map 原引用返回
    expect(applyLabelMapToG2Spec(spec, { columns: {}, values: {} })).toBe(spec);
    expect(applyLabelMapToG2Spec(spec, null)).toBe(spec);
  });

  it('table_value 表头与字符串枚举映射英文，数值 1 保持原值', () => {
    const data = {
      columns: ['region', 'status', 'flag', 'cnt'],
      rows: [{ region: '华东', status: '1', flag: 1, cnt: 1 }],
    };
    const labelMap = { columns: { region: 'Region', status: 'Status', flag: 'Flag', cnt: 'Count' }, values: { '1': 'Enabled' } };
    const { container } = render(
      <DashboardChart chartType="table_value" data={data} config={{ showIndex: false, numberThousands: false }} labelMap={labelMap} />,
    );
    const headers = [...container.querySelectorAll('thead th')].map(th => th.textContent);
    expect(headers).toEqual(['Region', 'Status', 'Flag', 'Count']);
    const cells = [...container.querySelectorAll('tbody tr:first-child td')].map(td => td.textContent?.trim());
    // region='华东' 不在 values 里不映射；status='1' 字符串映射 Enabled；flag/cnt 数值 1 绝不映射成 Enabled
    expect(cells).toEqual(['华东', 'Enabled', '1', '1']);
  });

  it('链接单元格只改显示文本，点击下钻 param_mapping 仍传原始值', () => {
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);
    // 带数值列 cnt：避免 coerceNumericColumns 把字符串枚举 '1' 归一成数字
    const data = { columns: ['status', 'cnt'], rows: [{ status: '1', cnt: 5 }] };
    const config = {
      links: [{ column: 'status', target_page_id: 77, open_mode: 'new_page', param_mapping: { target_status: 'status' } }],
    };
    const labelMap = { values: { '1': 'Enabled' } };
    const { container } = render(
      <DashboardChart chartType="table_value" data={data} config={config} labelMap={labelMap} />,
    );
    // getByText 返回最内层匹配节点（带 onClick 的链接 span，而非外层包裹 span）
    const clickable = screen.getByText('Enabled');
    expect(container.querySelector('tbody')).toContainElement(clickable);
    fireEvent.click(clickable);
    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(openSpy.mock.calls[0][0]).toContain('/page/77?target_status=1');
    expect(openSpy.mock.calls[0][0]).not.toContain('Enabled');
  });
});
