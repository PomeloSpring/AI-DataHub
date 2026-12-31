import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';
import * as G2 from '@antv/g2';
import DashboardChart, { buildG2Spec } from '../DashboardChart';
import { DashboardChartCard, ResponsiveDashboardCanvas } from '../DashboardCanvas';
import {
  badgePillToneStyle, badgeToneOf, cellBadgeRulesOf, resolveDashboardDesign,
  sanitizePack, sanitizePageHeader, visualConfig,
} from '@/lib/dashboardDesign';

/**
 * 主题包差异化视觉语言的通用渲染能力契约：
 * 全部由主题包/图表 config 的声明式旋钮驱动，不含任何主题名或看板 ID 特判。
 */
describe('主题包通用渲染旋钮契约', () => {
  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(800);
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(320);
    globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
    vi.spyOn(G2, 'Chart').mockImplementation(function (this: any) {
      this.options = vi.fn(); this.render = vi.fn(); this.destroy = vi.fn(); this.changeData = vi.fn();
    } as any);
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it('新视觉旋钮均在 VISUAL_KEYS 白名单内：visualConfig 与 sanitizePack(charts.*) 净化后保留', () => {
    const knobs = {
      areaStrokeWidth: 2, htmlLegend: true, leftAlignColumns: ['Clinic'], emptyDashed: true,
      donutTotalDecimals: 1, badgeGap: 8, tableLineHeight: 20, headerLineHeight: 16,
      legendSwatchRadius: 6, donutVAlign: 'flex-start', kpiDeltaLineHeight: 24,
    };
    const clean = visualConfig(knobs);
    for (const [k, v] of Object.entries(knobs)) expect(clean[k]).toEqual(v);

    const pack = sanitizePack({
      mode: 'light',
      charts: { combo: { ...knobs, unknownKnob: 'drop-me' } },
    });
    for (const [k, v] of Object.entries(knobs)) expect(pack.charts.combo[k]).toEqual(v);
    expect(pack.charts.combo.unknownKnob).toBeUndefined();
  });

  it('combo：htmlLegend 关闭 G2 图例并收窄顶部留白，areaStrokeWidth 独立控制面积描边线宽', () => {
    const config = {
      xCol: 'm',
      series: [
        { key: 'all', name: 'All scans', field: 'all', kind: 'area', color: '#158cfb' },
        { key: 'done', name: 'Completed', field: 'done', kind: 'line', color: '#003ac5' },
      ],
      htmlLegend: true, areaStrokeWidth: 2, lineWidth: 2.5, smooth: true,
    };
    const columns = ['m', 'all', 'done'];
    const rows = [{ m: '01', all: 10, done: 8 }, { m: '02', all: 12, done: 9 }];
    const spec: any = buildG2Spec('combo', columns, rows, config, false, 800, 320);
    expect(spec.legend).toBe(false);
    expect(spec.padding[0]).toBe(4);
    const areaMark = spec.children.find((c: any) => c.type === 'area');
    expect(areaMark).toBeTruthy();
    const areaLine = spec.children.find((c: any) => c.type === 'line' && c.legend?.color === false);
    const plainLine = spec.children.find((c: any) => c.type === 'line' && !c.legend);
    expect(areaLine.style.lineWidth).toBe(2);
    expect(plainLine.style.lineWidth).toBe(2.5);

    const defaultSpec: any = buildG2Spec('combo', columns, rows, { ...config, htmlLegend: false }, false, 800, 320);
    expect(defaultSpec.legend).toBeTruthy();
    expect(defaultSpec.padding[0]).toBeGreaterThanOrEqual(28);
    expect(defaultSpec.children.find((c: any) => c.type === 'line' && c.legend?.color === false).style.lineWidth).toBe(2);
  });

  it('combo HTML 图例：按 series 顺序渲染名称与色块，G2 画布挂载到图例下方的独立容器', async () => {
    const g2Spy = vi.mocked(G2.Chart);
    g2Spy.mockClear();
    const columns = ['m', 'scans', 'active'];
    const rows = [{ m: '2026-11', scans: 120, active: 30 }, { m: '2026-12', scans: 150, active: 34 }];
    render(
      <DashboardChart
        chartType="combo"
        data={{ columns, rows, unpaged: true }}
        config={{
          xCol: 'm', htmlLegend: true, legend: true,
          series: [
            { key: 'scans', name: 'Scans', field: 'scans', kind: 'bar', color: '#003ac5' },
            { key: 'active', name: 'Active scanners', field: 'active', kind: 'line', color: '#3fd2d5', right: true },
          ],
        }}
        style={{ position: 'relative', height: 320, width: 800 }}
      />,
    );
    const legend = screen.getByTestId('combo-html-legend');
    expect(legend.textContent).toContain('Scans');
    expect(legend.textContent).toContain('Active scanners');
    const swatches = screen.getAllByTestId('combo-legend-swatch');
    expect(swatches).toHaveLength(2);
    expect(swatches[0].style.background).toBeTruthy();
    await act(async () => {
      await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
    });
    expect(g2Spy).toHaveBeenCalledTimes(1);
    const g2Container = (g2Spy.mock.calls[0][0] as any)?.container;
    expect(g2Container).toBeTruthy();
    expect(legend.contains(g2Container)).toBe(false);
    expect(legend.nextElementSibling?.contains(g2Container)).toBe(true);
  });

  it('KPI：valueLineHeight 像素值转 px（不变成行高倍数），label 与 value 分组支持 space-between 两端对齐', () => {
    const { unmount } = render(
      <DashboardChart
        chartType="big_number_trend"
        chartName="Total scan volume"
        data={{ columns: ['v'], rows: [{ v: 15234 }], unpaged: true }}
        config={{
          kpiShowLabel: true, valueFontSize: 60, valueLineHeight: 60,
          kpiJustify: 'space-between', kpiGap: 0, kpiValueOffset: 0, kpiSubMarginTop: 12,
          noDeltaText: 'No earlier data',
          kpi: { valueField: 'v' },
        }}
        style={{ position: 'relative', height: 240, width: 360 }}
      />,
    );
    expect((screen.getByTestId('kpi-value').parentElement as HTMLElement).style.lineHeight).toBe('60px');
    expect(screen.getByTestId('kpi-card').style.justifyContent).toBe('space-between');
    expect(screen.getByTestId('kpi-card').style.gap).toBe('0');
    const label = screen.getByTestId('kpi-label');
    expect(label.parentElement).toBe(screen.getByTestId('kpi-card'));
    expect(label.nextElementSibling?.contains(screen.getByTestId('kpi-value'))).toBe(true);
    expect(screen.getByTestId('kpi-delta').textContent).toBe('No earlier data');
    unmount();

    render(
      <DashboardChart
        chartType="big_number_trend"
        data={{ columns: ['v'], rows: [{ v: 42 }], unpaged: true }}
        config={{ valueLineHeight: 36, kpi: { valueField: 'v' } }}
      />,
    );
    expect((screen.getByTestId('kpi-value').parentElement as HTMLElement).style.lineHeight).toBe('36px');
  });

  it('donut：图例列表弹性铺满右侧剩余宽度（不写死 maxWidth 360），donutTotalDecimals 生效', () => {
    render(
      <DashboardChart
        chartType="donut"
        data={{ columns: ['t', 'c'], rows: [{ t: 'A', c: 60 }, { t: 'B', c: 40 }], unpaged: true }}
        config={{ xCol: 't', yCol: 'c', donutTotalDecimals: 1 }}
        style={{ position: 'relative', height: 240, width: 480 }}
      />,
    );
    const legend = screen.getByTestId('donut-legend');
    expect(legend.style.maxWidth).toBe('');
    expect(legend.style.flex).toBe('1 1 0%');
    expect(screen.getByTestId('donut-total').textContent).toBe('100.0');
  });

  it('徽标别名 good/warn/bad/neutral：cellBadges 静态档、toneField 动态档、prefix+useCellValue 与药丸色映射全部生效', () => {
    expect(badgePillToneStyle('good').background).toContain('--success');
    expect(badgePillToneStyle('bad').background).toContain('--destructive');
    expect(badgePillToneStyle('warn').background).toContain('--warning');
    expect(badgePillToneStyle(undefined).background).toContain('--muted');
    expect(badgeToneOf('neutral')).toBe('slate');
    expect(badgeToneOf('unknown-tone')).toBe('slate');
    expect(cellBadgeRulesOf({
      cellBadges: [
        { field: 'a', prefix: '<script>', useCellValue: true },
        { field: 'b', prefix: 'Offline' },
      ],
    })).toEqual([{ field: 'b', value: '', label: '', tone: 'blue', prefix: 'Offline' }]);

    render(
      <DashboardChart
        chartType="table_value"
        data={{
          columns: ['status', 'status_tone', 'warranty'],
          rows: [
            { status: 'Offline since 12 Dec', status_tone: 'bad', warranty: 'Ends soon' },
            { status: 'Online', status_tone: 'good', warranty: 'Expired' },
          ],
          unpaged: true,
        }}
        config={{
          badgePill: true, badgeGap: 8,
          cellBadges: [
            { field: 'status', prefix: 'Offline', useCellValue: true, toneField: 'status_tone' },
            { field: 'status', value: 'Online', label: 'Online', tone: 'good' },
            { field: 'warranty', value: 'Ends soon', label: 'Ends soon', tone: 'warn' },
          ],
          hiddenColumns: ['status_tone'],
        }}
        style={{ position: 'relative', height: 200, width: 600 }}
      />,
    );
    const badges = screen.getAllByTestId('cell-badge');
    expect(badges).toHaveLength(3);
    expect(badges[0].textContent).toBe('Offline since 12 Dec');
    expect(badges[0].style.background).toContain('--destructive');
    expect(badges[1].textContent).toBe('Ends soon');
    expect(badges[1].style.background).toContain('--warning');
    expect(badges[2].textContent).toBe('Online');
    expect(badges[2].style.background).toContain('--success');
    expect(screen.queryAllByRole('columnheader', { name: 'status_tone' })).toHaveLength(0);
  });

  it('table_value：badgeFlagColumns 在同格追加徽标不改写目标列文本，sticky 表头/列对齐/tabular-nums/过滤后空态生效', () => {
    const { unmount } = render(
      <DashboardChart
        chartType="table_value"
        data={{
          columns: ['clinic', 'is_new', 'is_idle', 'last_scan', 'rate'],
          rows: [{ clinic: 'Clinic A', is_new: 1, is_idle: 0, last_scan: '2026-12-14', rate: 12.5 }],
          unpaged: true,
        }}
        config={{
          showIndex: false, badgePill: true, badgeGap: 8, headerCellPadding: '8px 12px', cellPadding: '10px 12px',
          tableFlushEdges: true, tableHeaderBg: '#ffffff', headerBg: '#ffffff',
          boldColumns: ['clinic'], leftAlignColumns: ['rate'], rightAlignColumns: ['last_scan'],
          columnLabels: { last_scan: 'Last scan' },
          badgeFlagColumns: [
            { field: 'is_new', targetField: 'clinic', label: 'New', tone: 'good' },
            { field: 'is_idle', targetField: 'clinic', label: 'No activity', tone: 'bad' },
          ],
          hiddenColumns: ['is_new', 'is_idle'],
        }}
        style={{ position: 'relative', height: 200, width: 600 }}
      />,
    );
    const headers = screen.getAllByRole('columnheader');
    expect(headers.map(h => h.textContent)).toEqual(['clinic', 'Last scan', 'rate']);
    for (const th of headers) {
      expect(th.style.position).toBe('sticky');
      expect(th.style.top).toBe('0px');
    }
    expect(headers[2].style.textAlign).toBe('left'); // leftAlignColumns 覆盖数值右对齐
    expect(headers[1].style.textAlign).toBe('right'); // rightAlignColumns 让字符串日期右对齐
    const bodyRow = screen.getAllByRole('row')[1];
    const cells = Array.from(bodyRow.querySelectorAll('td')) as HTMLElement[];
    expect(cells[0].textContent).toContain('Clinic A');
    expect(cells[0].querySelector('[data-testid="flag-badge"]')?.textContent).toBe('New');
    expect(cells[0].textContent).not.toContain('No activity');
    expect(cells[1].style.textAlign).toBe('right');
    expect(cells[1].style.fontVariantNumeric).toBe('tabular-nums');
    expect(cells[2].style.textAlign).toBe('left');
    unmount();

    render(
      <DashboardChart
        chartType="table_value"
        data={{ columns: ['clinic'], rows: [{ clinic: 'A' }], unpaged: true }}
        config={{ enablePagination: false, filters: [{ field: 'clinic', op: 'eq', value: 'B' }], emptyText: 'Every clinic has scanned in this period.' }}
        style={{ position: 'relative', height: 200, width: 400 }}
      />,
    );
    expect(screen.getByTestId('table-empty').textContent).toBe('Every clinic has scanned in this period.');
    expect(screen.getByTestId('table-empty').style.borderStyle).toBe('dashed');
  });

  it('table_value：tableLineHeight/headerLineHeight 数字转 px 真实落到 table/th，未配置时保持 1.5 零变化', () => {
    const { unmount } = render(
      <DashboardChart
        chartType="table_value"
        data={{ columns: ['name', 'v'], rows: [{ name: 'A', v: 1 }], unpaged: true }}
        config={{ tableFontSize: 14, tableLineHeight: 20, headerLineHeight: 16 }}
        style={{ position: 'relative', height: 200, width: 400 }}
      />,
    );
    const table = screen.getAllByRole('columnheader')[0].closest('table') as HTMLElement;
    expect(table.style.lineHeight).toBe('20px');
    for (const th of screen.getAllByRole('columnheader')) expect(th.style.lineHeight).toBe('16px');
    unmount();

    const second = render(
      <DashboardChart
        chartType="table_value"
        data={{ columns: ['name', 'v'], rows: [{ name: 'A', v: 1 }], unpaged: true }}
        config={{ tableLineHeight: 1.4 }}
        style={{ position: 'relative', height: 200, width: 400 }}
      />,
    );
    const multTable = screen.getAllByRole('columnheader')[0].closest('table') as HTMLElement;
    expect(multTable.style.lineHeight).toBe('1.4');
    second.unmount();

    render(
      <DashboardChart
        chartType="table_value"
        data={{ columns: ['name', 'v'], rows: [{ name: 'A', v: 1 }], unpaged: true }}
        config={{}}
        style={{ position: 'relative', height: 200, width: 400 }}
      />,
    );
    const defaultTable = screen.getAllByRole('columnheader')[0].closest('table') as HTMLElement;
    expect(defaultTable.style.lineHeight).toBe('1.5');
    for (const th of screen.getAllByRole('columnheader')) expect(th.style.lineHeight).toBe('');
  });

  it('progress_rank：空数据在 emptyDashed=true 时渲染虚线框文案而非静默空白', () => {
    render(
      <DashboardChart
        chartType="progress_rank"
        data={{ columns: ['k', 'v'], rows: [], unpaged: true }}
        config={{ xCol: 'k', yCol: 'v', emptyDashed: true, emptyText: 'No records for this selection.' }}
      />,
    );
    expect(screen.getByTestId('empty-dashed').textContent).toBe('No records for this selection.');
  });

  it('sanitizePageHeader：纯文本保留，HTML/脚本或空对象返回 null', () => {
    expect(sanitizePageHeader({ title: '  Executive overview ', intro: ' How widely ' })).toEqual({
      title: 'Executive overview', intro: 'How widely',
    });
    expect(sanitizePageHeader({ title: '<img src=x onerror=alert(1)>' })).toBeNull();
    expect(sanitizePageHeader({ title: '' })).toBeNull();
    expect(sanitizePageHeader('bad')).toBeNull();
  });

  it('DashboardChartCard：非 embed 非控件卡消费 cardPadding 内缩与 titleFontWeight，未配置时 inset=0 零变化', () => {
    const design = resolveDashboardDesign({}, [], {});
    const baseChart: any = {
      id: 901, dashboard_id: 88, name: 'Active scanners', chart_type: 'big_number_trend',
      source_type: 'dataset', source_id: 1,
      config: { kpiShowLabel: true, cardPadding: '20px', kpi: { valueField: 'v' } },
      position: { x: 0, y: 0, w: 400, h: 200 },
      data_cache: JSON.stringify({ columns: ['v'], rows: [{ v: 42 }], unpaged: true }),
    };
    const { unmount } = render(
      <DashboardChartCard chart={baseChart} design={design} items={[]} dashboardId={88} />,
    );
    const value = screen.getByTestId('kpi-value');
    const inner = value.closest('.adh-chart-card > div.relative.min-h-0')?.firstElementChild as HTMLElement;
    expect(inner).toBeTruthy();
    expect(inner.style.inset).toBe('20px');
    expect(screen.getAllByText('Active scanners')[0].style.fontWeight).toBe('600');
    unmount();

    const bare = { ...baseChart, config: { kpiShowLabel: true, cardPadding: '0px 20px 20px 20px', headerPadding: '20px 20px 0px 20px', titleFontWeight: 700, kpi: { valueField: 'v' } } };
    render(<DashboardChartCard chart={bare} design={design} items={[]} dashboardId={88} />);
    expect(screen.getAllByText('Active scanners')[0].style.fontWeight).toBe('700');
    const inner2 = screen.getByTestId('kpi-value').closest('.adh-chart-card > div.relative.min-h-0')?.firstElementChild as HTMLElement;
    expect(inner2.style.inset).toBe('0px 20px 20px 20px');
  });

  it('ResponsiveDashboardCanvas：pageHeader 与 maxWidth 通用生效、与 .grid 平级；embed 变体不渲染页头', () => {
    const dashboard: any = {
      id: 88,
      filters: {
        design: {
          version: 3,
          page: { version: 3, maxWidth: 1440, gap: { desktop: 16, tablet: 16, mobile: 12, screen: 16 } },
          pageHeader: { title: 'Scanner utilization', intro: 'What is being scanned, how often, and by whom.' },
        },
      },
      charts: [{
        id: 1, dashboard_id: 88, name: 'KPI', chart_type: 'big_number_trend',
        config: { kpi: { valueField: 'v' }, pageLayout: { version: 3, desktop: { x: 0, y: 0, w: 12, h: 32 } } },
        position: { x: 0, y: 0, w: 400, h: 128 },
        data_cache: JSON.stringify({ columns: ['v'], rows: [{ v: 1 }], unpaged: true }),
      }],
    };
    const { container, unmount } = render(<ResponsiveDashboardCanvas dashboard={dashboard} breakpoint="desktop" />);
    const root = container.querySelector('.adh-page-canvas') as HTMLElement;
    expect(root.style.maxWidth).toBe('1440px');
    const header = screen.getByTestId('dashboard-page-header');
    expect(header.querySelector('h1')?.textContent).toBe('Scanner utilization');
    expect(header.textContent).toContain('What is being scanned, how often, and by whom.');
    expect(header.nextElementSibling?.classList.contains('grid')).toBe(true);
    unmount();

    render(<ResponsiveDashboardCanvas dashboard={dashboard} breakpoint="desktop" variant="embed" />);
    expect(screen.queryByTestId('dashboard-page-header')).toBeNull();
  });
});
