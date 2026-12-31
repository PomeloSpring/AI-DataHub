import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as G2 from '@antv/g2';
import DashboardChart from '../DashboardChart';

describe('Executive 主题语言图元真实渲染消费', () => {
  beforeEach(() => {
    globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
    vi.spyOn(G2, 'Chart').mockImplementation(function (this: any) {
      this.options = vi.fn(); this.render = vi.fn(); this.destroy = vi.fn(); this.changeData = vi.fn();
    } as any);
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it('HTML KPI：kpiDeltaStyle=arrow 显式启用图标环比 + label 旋钮 + 排版旋钮，且不建 G2 实例', () => {
    const g2Spy = vi.mocked(G2.Chart);
    g2Spy.mockClear();
    render(
      <DashboardChart
        chartType="big_number_trend"
        chartName="Total scan volume"
        data={{ columns: ['v', 'd'], rows: [{ v: 15234, d: 4.2 }], unpaged: true }}
        config={{
          kpiBareCard: true, cardPadding: 24, valueColor: '#ffffff',
          valueFontSize: 60, valueLineHeight: 60, valueFontWeight: 700, valueFontFamily: 'display',
          kpiShowLabel: true, kpiLabelFontSize: 14, kpiLabelColor: 'rgba(255,255,255,0.8)',
          kpiJustify: 'space-between', kpiGap: 0, kpiValueOffset: 0, kpiDeltaColor: '#ffffff',
          kpiDeltaStyle: 'arrow', kpiSubMarginTop: 12,
          kpi: { valueField: 'v', deltaField: 'd', deltaDecimals: 1, deltaLabel: 'vs previous 30 days' },
        }}
        style={{ position: 'relative', height: 240, width: 360 }}
      />,
    );
    expect(g2Spy).not.toHaveBeenCalled();
    expect(screen.getByTestId('kpi-label').textContent).toBe('Total scan volume');
    expect(screen.getByTestId('kpi-value').textContent).toBe('15,234');
    const delta = screen.getByTestId('kpi-delta');
    expect(delta.textContent).toContain('+4.2%');
    expect(delta.textContent).toContain('vs previous 30 days');
    expect(delta.style.marginTop).toBe('12px');
    expect(delta.style.lineHeight).toBe('16px');
    expect(delta.querySelector('svg')).toBeTruthy();
    expect(screen.getByTestId('kpi-card').style.justifyContent).toBe('space-between');
  });

  it('HTML KPI kpiDeltaLineHeight 显式配置后覆盖 arrow 副行行高（数字转 px）', () => {
    render(
      <DashboardChart
        chartType="big_number_trend"
        data={{ columns: ['v', 'd'], rows: [{ v: 100, d: 4.2 }], unpaged: true }}
        config={{ kpiDeltaStyle: 'arrow', kpiDeltaLineHeight: 24, kpi: { valueField: 'v', deltaField: 'd' } }}
      />,
    );
    expect(screen.getByTestId('kpi-delta').style.lineHeight).toBe('24px');
  });

  it('HTML KPI 默认（未设 kpiDeltaStyle）保持文本 ↑/↓ 版式兼容存量', () => {
    render(
      <DashboardChart
        chartType="big_number_trend"
        data={{ columns: ['v', 'd'], rows: [{ v: 100, d: 4.2 }], unpaged: true }}
        config={{ kpi: { valueField: 'v', deltaField: 'd', deltaLabel: 'vs previous period' } }}
      />,
    );
    expect(screen.getByTestId('kpi-delta').textContent).toBe('↑ +4.2% vs previous period');
    expect(screen.getByTestId('kpi-delta').querySelector('svg')).toBeNull();
  });

  it('donut：SVG 扇区 + 中心千分位总值与 caption + 右侧图例数值与整数百分比，且不走 G2', () => {
    const g2Spy = vi.mocked(G2.Chart);
    g2Spy.mockClear();
    render(
      <DashboardChart
        chartType="donut"
        data={{
          columns: ['tier', 'cnt'],
          rows: [{ tier: 'High', cnt: 60 }, { tier: 'Medium', cnt: 30 }, { tier: 'Low', cnt: 10 }],
          unpaged: true,
        }}
        config={{ xCol: 'tier', yCol: 'cnt', donutCaption: 'Scanners' }}
        style={{ position: 'relative', height: 240, width: 480 }}
      />,
    );
    expect(g2Spy).not.toHaveBeenCalled();
    expect(screen.getAllByTestId('donut-slice')).toHaveLength(3);
    expect(screen.getByTestId('donut-total').textContent).toBe('100');
    const legend = screen.getByTestId('donut-legend');
    expect(legend.textContent).toContain('High');
    expect(legend.textContent).toContain('60');
    expect(legend.textContent).toContain('60%');
  });

  it('progress_rank：条宽相对最大值归一、percentField 取真实列百分比并加后缀、labelPrefix 生效', () => {
    render(
      <DashboardChart
        chartType="progress_rank"
        data={{
          columns: ['site', 'scans', 'share'],
          rows: [
            { site: 'EU', scans: 2000, share: 50 },
            { site: 'CN', scans: 1000, share: 25 },
          ],
          unpaged: true,
        }}
        config={{ xCol: 'site', yCol: 'scans', percentField: 'share', percentSuffix: '%', barFill: 'linear-gradient(90deg, #003ac5, #158cfb)', barHeight: 6, barGap: 12 }}
      />,
    );
    const rows = screen.getAllByTestId('progress-rank-row');
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('2,000');
    expect(rows[0].textContent).toContain('50%');
    const bars = screen.getAllByTestId('progress-rank-bar');
    expect(parseFloat(bars[0].style.width)).toBe(100);
    expect(parseFloat(bars[1].style.width)).toBe(50);
    expect(bars[0].style.background).toContain('linear-gradient');
  });

  it('table_value：columnLabels/小数位/前后缀/药丸徽标/1px 表线/首末列贴边/末行无线/非 mono 数字全部真实生效', () => {
    render(
      <DashboardChart
        chartType="table_value"
        data={{
          columns: ['clinic', 'rate', 'tier'],
          rows: [
            { clinic: 'A', rate: 0.9123, tier: 'ok' },
            { clinic: 'B', rate: 0.8, tier: 'other' },
          ],
          unpaged: true,
        }}
        config={{
          showIndex: false, striped: false, enablePagination: false, badgePill: true,
          tableFontSize: 14, headerFontSize: 12, headerFontWeight: 600, headerCellPadding: '8px 12px', cellPadding: '10px 12px',
          tableBorderWidth: 1, tableFlushEdges: true, tableLastRowBorder: false, tableMonoNumbers: false,
          columnLabels: { clinic: 'Clinic', rate: 'Utilization' }, percentColumns: ['rate'], columnDecimals: { rate: 2 }, columnSuffix: { rate: '%' },
          cellBadges: [{ field: 'tier', value: 'ok', label: 'Healthy', tone: 'green' }],
        }}
      />,
    );
    expect(screen.getByRole('columnheader', { name: 'Clinic' })).toBeInTheDocument();
    const headers = screen.getAllByRole('columnheader');
    expect(headers[0].style.paddingLeft).toBe('0px');
    expect(headers[0].style.paddingRight).toBe('12px');
    expect(headers[2].style.paddingRight).toBe('0px');
    expect((headers[0].parentElement as HTMLElement).style.borderBottom).toContain('1px');
    expect(screen.getByText('91.23%')).toBeInTheDocument();
    expect(screen.getByText('80.00%')).toBeInTheDocument();
    const badge = screen.getByTestId('cell-badge');
    expect(badge.style.borderRadius).toBe('999px');
    expect(Number.parseFloat(badge.style.borderTopWidth)).toBe(0);
    const bodyRows = screen.getAllByRole('row').slice(1);
    expect((bodyRows[0] as HTMLElement).style.borderBottom).toContain('1px');
    expect(Number.parseFloat((bodyRows[1] as HTMLElement).style.borderBottomWidth)).toBe(0);
  });

  it('donut：legendSwatchRadius 默认 2px、配置后图例色块消费该半径，donutVAlign 未配保持整体居中、配置后靠上对齐', () => {
    const data = { columns: ['m', 'v'], rows: [{ m: 'A', v: 10 }, { m: 'B', v: 5 }], unpaged: true };
    const baseCfg = { xCol: 'm', yCol: 'v' };
    const { unmount } = render(<DashboardChart chartType="donut" data={data} config={baseCfg} />);
    const legendItems = () => screen.getByTestId('donut-legend').querySelectorAll('li');
    expect((legendItems()[0].firstElementChild as HTMLElement).style.borderRadius).toBe('2px');
    const defaultRoot = screen.getByTestId('donut-chart');
    expect(defaultRoot.style.flexDirection).not.toBe('column');
    expect(defaultRoot.style.alignItems).toBe('center');
    unmount();

    render(<DashboardChart chartType="donut" data={data} config={{ ...baseCfg, legendSwatchRadius: 6, donutVAlign: 'flex-start' }} />);
    const root = screen.getByTestId('donut-chart');
    expect(root.style.flexDirection).toBe('column');
    expect(root.style.justifyContent).toBe('flex-start');
    expect(legendItems()).toHaveLength(2);
    for (const li of Array.from(legendItems())) {
      expect((li.firstElementChild as HTMLElement).style.borderRadius).toBe('6px');
    }
  });

  it('combo：htmlLegend 色块圆角默认 2px，legendSwatchRadius 配置后真实消费', () => {
    const data = { columns: ['m', 'a'], rows: [{ m: '01', a: 3 }, { m: '02', a: 5 }], unpaged: true };
    const baseCfg = { xCol: 'm', htmlLegend: true, series: [{ key: 'a', name: 'Scans', field: 'a', kind: 'bar' }] };
    const { unmount } = render(<DashboardChart chartType="combo" data={data} config={baseCfg} />);
    expect((screen.getByTestId('combo-legend-swatch') as HTMLElement).style.borderRadius).toBe('2px');
    unmount();
    render(<DashboardChart chartType="combo" data={data} config={{ ...baseCfg, legendSwatchRadius: 6 }} />);
    expect((screen.getByTestId('combo-legend-swatch') as HTMLElement).style.borderRadius).toBe('6px');
  });
});
