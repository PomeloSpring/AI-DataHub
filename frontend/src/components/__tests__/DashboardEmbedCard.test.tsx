/**
 * 嵌入卡片模式（variant="embed"）与卡片内部 HTML KPI / 表格徽标的契约测试。
 *
 * 锁四件事（用户拍板 + 护栏）：
 *  1. embed 卡片不渲染任何右上角 actions、不渲染卡片内悬浮 .chart-refresh-btn；只显示标题+副标题+内容；
 *     站内默认 variant="default" 原样保留 actions 与刷新入口（零回归）。
 *  2. 加载态出骨架屏（卡片容器高度由 h-full 保持，不塌成 0 高）；异常态显式展示完整 notice（含排队原因，不截断）
 *     + 卡内「重试」按钮调 refreshSingleChart，且优先于旧缓存展示（不拿旧数冒充成功）。
 *  3. config.kpi 走 HTML KPI 分支（主值 + 环比 + captionTemplate 副行），颜色/字号走 visual/config 令牌。
 *  4. table_value 真实消费 hiddenColumns、cellBadges、badgeFlagColumns（targetField 并列多徽标）与 config.filters 行过滤。
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as G2 from '@antv/g2';
import { DashboardChartCard } from '../DashboardCanvas';
import { resolveDashboardDesign } from '@/lib/dashboardDesign';
import { useDashboardStore, type DashboardChart as ChartModel } from '@/stores/dashboardStore';

const design = () => resolveDashboardDesign({}, [], { theme: 'light' });

function makeChart(over: Record<string, any> = {}): ChartModel {
  return {
    id: 901, dashboard_id: 88, name: '诊所使用排行', chart_type: 'table_value',
    source_type: 'dataset', source_id: 10, config: {},
    position: { x: 0, y: 0, w: 400, h: 240 },
    data_cache: JSON.stringify({ columns: ['name'], rows: [{ name: 'A' }], unpaged: true }),
    ...over,
  } as ChartModel;
}

beforeEach(() => {
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  vi.spyOn(G2, 'Chart').mockImplementation(function (this: any) {
    this.options = vi.fn(); this.render = vi.fn(); this.destroy = vi.fn(); this.changeData = vi.fn();
  } as any);
  useDashboardStore.setState({
    currentId: 88, dashboards: [], chartCache: {}, paramDiagnostics: {},
    refreshingChartIds: new Set(), refreshingBoardIds: new Set(), boardRefreshedIds: new Set(),
    paramValues: {}, pageParamValues: {},
  } as any);
});

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('DashboardChartCard embed 模式', () => {
  it('正常态：标题+副标题+内容，无 actions、无悬浮刷新按钮；default 模式保留 actions 与刷新按钮', () => {
    const chart = makeChart({
      config: { description: '支持统计周期与区域筛选' },
      data_cache: JSON.stringify({
        columns: ['诊所', '级别', 'new_flag', 'no_activity_flag'], unpaged: true,
        rows: [
          { 诊所: '甲诊所', 级别: 'high', new_flag: 1, no_activity_flag: 1 },
          { 诊所: '乙诊所', 级别: 'low', new_flag: 0, no_activity_flag: 0 },
          { 诊所: '丙诊所', 级别: 'low', new_flag: 0, no_activity_flag: 0 },
        ],
      }),
    });
    chart.config = {
      ...chart.config, showIndex: false, enablePagination: false,
      hiddenColumns: ['new_flag', 'no_activity_flag'],
      cellBadges: [{ field: '级别', value: 'high', label: '高活跃', tone: 'green' }],
      badgeFlagColumns: [
        { field: 'new_flag', targetField: '诊所', label: 'New', tone: 'blue' },
        { field: 'no_activity_flag', targetField: '诊所', label: 'No activity', tone: 'amber' },
      ],
      filters: [{ field: '级别', op: 'eq', value: 'high' }],
    };

    const embed = render(
      <DashboardChartCard chart={chart} design={design()} items={[]} variant="embed"
        actions={<button type="button">更多导出</button>} />,
    );
    expect(screen.getByText('诊所使用排行')).toBeInTheDocument();
    expect(screen.getByText('支持统计周期与区域筛选')).toBeInTheDocument();
    expect(screen.queryByText('更多导出')).toBeNull();
    expect(embed.container.querySelector('.chart-refresh-btn')).toBeNull();

    // 行过滤：乙诊所被滤掉；隐藏列不出表头；甲诊所同时带 New + No activity + 级别徽标
    expect(screen.queryByText('乙诊所')).toBeNull();
    expect(screen.queryByText('丙诊所')).toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'new_flag' })).toBeNull();
    expect(screen.getByRole('columnheader', { name: '诊所' })).toBeInTheDocument();
    expect(screen.getByTestId('cell-badge')).toHaveTextContent('高活跃');
    const flagBadges = screen.getAllByTestId('flag-badge');
    expect(flagBadges.map(el => el.textContent)).toEqual(['New', 'No activity']);
    embed.unmount();

    const normal = render(
      <DashboardChartCard chart={makeChart()} design={design()} items={[]}
        actions={<button type="button">更多导出</button>} />,
    );
    expect(screen.getByText('更多导出')).toBeInTheDocument();
    expect(normal.container.querySelector('.chart-refresh-btn')).toBeTruthy();
  });

  it('加载骨架屏保持卡片容器 h-full；notice 存在时优先完整报错并提供卡内重试（不拿旧缓存冒充成功）', () => {
    const longNotice = `取数未完成：数据源并发排队超时（QueryQueueTimeout），当前上限 8 并发、排队预算 10 秒。${'请稍后重试。'.repeat(30)}`;
    const chart = makeChart();
    useDashboardStore.setState({
      chartCache: { [chart.id]: JSON.stringify({ columns: ['旧列'], rows: [{ 旧列: '旧数据' }], unpaged: true }) },
      paramDiagnostics: { [chart.id]: { unbound: [], notes: [], notice: longNotice } as any },
    });
    const retrySpy = vi.spyOn(useDashboardStore.getState(), 'refreshSingleChart').mockResolvedValue(true);
    const view = render(<DashboardChartCard chart={chart} design={design()} items={[]} variant="embed" />);
    const alert = screen.getByTestId('embed-chart-error');
    expect(alert).toHaveTextContent(longNotice);
    expect(alert.querySelector('.whitespace-pre-wrap')?.textContent).toBe(longNotice);
    expect(screen.queryByText('旧数据')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(retrySpy).toHaveBeenCalledWith(chart.id, expect.objectContaining({ dashboardId: 88 }));
    view.unmount();

    useDashboardStore.setState({
      chartCache: {}, paramDiagnostics: {}, refreshingChartIds: new Set([chart.id]),
    } as any);
    const loading = render(<DashboardChartCard chart={makeChart({ data_cache: null })} design={design()} items={[]} variant="embed" />);
    expect(screen.getByTestId('embed-chart-skeleton')).toBeInTheDocument();
    expect(loading.container.querySelector('.adh-chart-card')?.className).toContain('h-full');
  });

  it('KPI 卡分支在 embed 卡片内经 resolveChartDesign 管线渲染主值、环比与副说明，且不建 G2 实例', () => {
    const g2Spy = vi.spyOn(G2, 'Chart');
    g2Spy.mockClear();
    const chart = makeChart({
      name: '扫描总量', chart_type: 'big_number_trend',
      config: {
        description: '窗口内扫描总次数', yCol: '扫描总量',
        kpi: { valueField: '扫描总量', deltaField: '环比', unit: '次', captionField: '完成率', captionTemplate: '完成率 {value}%' },
      },
      data_cache: JSON.stringify({ columns: ['扫描总量', '环比', '完成率'], rows: [{ 扫描总量: 15234, 环比: 4.2, 完成率: 91.3 }], unpaged: true }),
    });
    const packItems: any = [{
      id: 5, code: 'tp_executive', name: 'Executive 浅色运营主题', category: 'theme_pack', chart_type: '',
      style_config: { mode: 'light', palette: ['#1D6FE0'], card: { valueColor: '#123456' }, charts: { default: { cardRadius: 12 } } },
      is_active: 1, is_enabled: 1, is_builtin: 0, sort_order: 1,
    }];
    const themed = resolveDashboardDesign({ design: { themePack: 'tp_executive' } }, packItems, { theme: 'light' });
    const { container } = render(<DashboardChartCard chart={chart} design={themed} items={packItems} variant="embed" />);
    expect(screen.getByTestId('kpi-card').style.color).toBe('rgb(18, 52, 86)');
    expect((container.querySelector('.adh-chart-card') as HTMLElement | null)?.style.borderRadius).toBe('12px');
    expect(screen.getByTestId('kpi-card')).toBeInTheDocument();
    expect(screen.getByTestId('kpi-value').textContent).toContain('15,234');
    expect(screen.getByTestId('kpi-delta').textContent).toContain('+4.2% vs previous period');
    expect(screen.getByTestId('kpi-caption').textContent).toBe('完成率 91.3%');
    expect(g2Spy).not.toHaveBeenCalled();
    expect(document.querySelector('.chart-refresh-btn')).toBeNull();
  });

  it('单图深蓝渐变 cardBg + 白字覆盖真实落到卡片外层 background 与标题/主值颜色，其它卡片不受影响', () => {
    const grad = 'linear-gradient(135deg, #2563eb 0%, #1e3a8a 100%)';
    const hero = makeChart({
      name: 'Total scan volume', chart_type: 'big_number_trend',
      config: { yCol: '扫描总量', cardBg: grad, titleColor: '#ffffff', valueColor: '#ffffff', labelColor: '#dbeafe',
        kpi: { valueField: '扫描总量', deltaField: '环比', unit: '' } },
      data_cache: JSON.stringify({ columns: ['扫描总量', '环比'], rows: [{ 扫描总量: 10862, 环比: 10.4 }], unpaged: true }),
    });
    const plain = makeChart({ id: 902, name: 'Deployed scanners', chart_type: 'big_number_trend',
      config: { yCol: '扫描总量', kpi: { valueField: '扫描总量' } },
      data_cache: JSON.stringify({ columns: ['扫描总量'], rows: [{ 扫描总量: 37 }], unpaged: true }) });
    const d = design();
    const { container, rerender } = render(<DashboardChartCard chart={hero} design={d} items={[]} dashboardId={88} />);
    const card = container.querySelector('.adh-chart-card') as HTMLElement;
    expect(card.getAttribute('style')).toContain('linear-gradient');
    expect(screen.getByTestId('kpi-value').style.color || screen.getByTestId('kpi-card').style.color).toBe('rgb(255, 255, 255)');
    expect(screen.getByTestId('kpi-card').style.color).toBe('rgb(255, 255, 255)');
    // 卡片标题栏文字颜色取本图 titleColor
    const header = Array.from(card.querySelectorAll('div')).find(el => el.textContent?.includes('Total scan volume') && el.getAttribute('style')?.includes('color: rgb(255, 255, 255)'));
    expect(header).toBeTruthy();

    rerender(<DashboardChartCard chart={plain} design={d} items={[]} dashboardId={88} />);
    const plainCard = container.querySelector('.adh-chart-card') as HTMLElement;
    expect(plainCard.getAttribute('style')).not.toContain('linear-gradient');
  });
});
