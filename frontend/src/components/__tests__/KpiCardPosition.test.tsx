import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import * as G2 from '@antv/g2';
import DashboardChart from '../DashboardChart';
import PropertyPanel from '../editor/PropertyPanel';

import { resolveChartDesign, visualConfig } from '@/lib/dashboardDesign';
import { toast } from '@/lib/toast';
import client from '@/api/client';
import type { DashboardChart as ChartModel } from '@/stores/dashboardStore';

const kpiChart = (config: Record<string, any> = {}) => ({
  id: 11, dashboard_id: 99, name: '在线设备数', chart_type: 'big_number_trend',
  source_type: 'dataset', source_id: 301,
  config: { kpiShowLabel: true, kpi: { valueField: 'v', caption: '在线占比 0.74%' }, ...config },
  position: { x: 0, y: 0, w: 400, h: 280 },
  data_cache: JSON.stringify({ columns: ['v'], rows: [{ v: 175 }], unpaged: true }),
}) as unknown as ChartModel;

function renderKpi(config: Record<string, any> = {}) {
  return render(
    <DashboardChart
      chartType="big_number_trend"
      chartName="在线设备数"
      data={{ columns: ['v', 'd'], rows: [{ v: 175, d: 3.1 }], unpaged: true }}
      config={{
        kpiShowLabel: true, kpi: { valueField: 'v', caption: '在线占比 0.74%' },
        ...config,
      }}
      style={{ position: 'relative', height: 240, width: 360 }}
    />,
  );
}

function panelProps(selectedChart: any, onWidgetConfigChange = vi.fn()) {
  return {
    isOpen: true, onClose: () => {}, selectedChart, selectedElementType: 'control' as const,
    canvasSize: { width: 1920, height: 1080 }, setCanvasSize: () => {}, canvasBgColor: '', setCanvasBgColor: () => {},
    gridSize: 20, setGridSize: () => {}, scale: 1, setScale: () => {}, allCharts: [selectedChart],
    isNewChart: () => false, onPropertyChange: () => {}, onPositionChange: () => {},
    onWidgetConfigChange, onDelete: () => {}, tab: 'appearance', onTab: () => {},
  };
}

describe('KPI 卡片文字与数据位置配置（通用旋钮三方同步）', () => {
  beforeEach(() => {
    globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
    vi.spyOn(G2, 'Chart').mockImplementation(function (this: any) {
      this.options = vi.fn(); this.render = vi.fn(); this.destroy = vi.fn(); this.changeData = vi.fn();
    } as any);
    vi.spyOn(toast, 'error').mockReturnValue(0);
    vi.spyOn(client, 'get').mockResolvedValue({ data: { items: [], columns: [], rows: [] } });
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it('kpiAlign 进入 VISUAL_KEYS 白名单，卡级覆盖优先于主题包、空串回退主题默认', () => {
    expect(visualConfig({ kpiAlign: 'center', kpiSubFontSize: 16 })).toEqual({ kpiAlign: 'center', kpiSubFontSize: 16 });
    const screenDesign = { pack: { charts: { big_number_trend: { kpiJustify: 'flex-start' } } } } as any;
    const byPack = resolveChartDesign({}, screenDesign, [], 'big_number_trend');
    expect(byPack.config.kpiJustify).toBe('flex-start');

    const byOverride = resolveChartDesign({ kpiJustify: 'center', kpiAlign: 'flex-end' }, screenDesign, [], 'big_number_trend');
    expect(byOverride.config.kpiJustify).toBe('center');
    expect(byOverride.config.kpiAlign).toBe('flex-end');

    const backToPack = resolveChartDesign({ kpiJustify: '' }, screenDesign, [], 'big_number_trend');
    expect(backToPack.config.kpiJustify).toBe('flex-start');
  });

  it('渲染器：未传新键时保持存量默认（垂直居中、左对齐、内边距 12px 16px）', () => {
    renderKpi();
    const card = screen.getByTestId('kpi-card');
    expect(card.style.justifyContent).toBe('center');
    expect(card.style.alignItems).toBe('flex-start');
    expect(card.style.padding).toBe('12px 16px');
  });

  it('渲染器：kpiJustify / kpiAlign 同时驱动容器对齐与文本对齐，cardPadding 空串不清零内边距', () => {
    renderKpi({ kpiJustify: 'flex-end', kpiAlign: 'center', cardPadding: '' });
    const card = screen.getByTestId('kpi-card');
    expect(card.style.justifyContent).toBe('flex-end');
    expect(card.style.alignItems).toBe('center');
    expect(card.style.padding).toBe('12px 16px');
    expect(screen.getByTestId('kpi-label').style.textAlign).toBe('center');
    const valueBox = screen.getByTestId('kpi-value').closest('div')!.parentElement as HTMLElement;
    expect(valueBox.style.alignItems).toBe('center');
    expect(valueBox.style.textAlign).toBe('center');

    cleanup();
    renderKpi({ kpiAlign: 'flex-end' });
    expect(screen.getByTestId('kpi-card').style.alignItems).toBe('flex-end');
    expect(screen.getByTestId('kpi-label').style.textAlign).toBe('right');
  });

  it('渲染器：颜色键回退 labelColor，显式 kpiLabelColor 优先', () => {
    renderKpi({ labelColor: '#dbeafe' });
    expect(screen.getByTestId('kpi-label').style.color).toBe('rgb(219, 234, 254)');
    expect(screen.getByTestId('kpi-caption').style.color).toBe('rgb(219, 234, 254)');

    cleanup();
    renderKpi({ labelColor: '#dbeafe', kpiLabelColor: '#ffffff' });
    expect(screen.getByTestId('kpi-label').style.color).toBe('rgb(255, 255, 255)');
    expect(screen.getByTestId('kpi-caption').style.color).toBe('rgb(219, 234, 254)');
  });

  it('编辑器外观面板：暴露垂直/水平位置与内边距控件并真实发出配置变更', () => {
    const onChange = vi.fn();
    render(<PropertyPanel {...panelProps(kpiChart(), onChange)} />);
    expect(screen.getByText('文字与数据位置（卡片内）')).toBeTruthy();

    fireEvent.click(screen.getByLabelText('KPI垂直位置'));
    fireEvent.click(screen.getByRole('option', { name: '垂直居中' }));
    expect(onChange).toHaveBeenCalledWith(11, 'kpiJustify', 'center');

    fireEvent.click(screen.getByLabelText('KPI水平对齐'));
    fireEvent.click(screen.getByRole('option', { name: '右对齐' }));
    expect(onChange).toHaveBeenCalledWith(11, 'kpiAlign', 'flex-end');

    fireEvent.change(screen.getByLabelText('KPI卡片内边距'), { target: { value: '32' } });
    expect(onChange).toHaveBeenCalledWith(11, 'cardPadding', 32);

    fireEvent.click(screen.getByLabelText('KPI显示标签'));
    expect(onChange).toHaveBeenCalledWith(11, 'kpiShowLabel', false);
  });

  it('编辑器外观面板：KPI 卡深底预设一次性带上 kpiLabelColor/kpiCaptionColor，标签颜色控件直写 kpiLabelColor', () => {
    const onChange = vi.fn();
    render(<PropertyPanel {...panelProps(kpiChart(), onChange)} />);

    fireEvent.click(screen.getByRole('button', { name: '背景预设 深海蓝白字' }));
    expect(onChange).toHaveBeenCalledTimes(1);
    const patch = onChange.mock.calls[0][1];
    expect(patch.cardBg).toContain('linear-gradient');
    expect(patch.valueColor).toBe('#ffffff');
    expect(patch.kpiLabelColor).toBe('#dbeafe');
    expect(patch.kpiCaptionColor).toBe('#dbeafe');

    fireEvent.change(screen.getByLabelText('标签颜色'), { target: { value: '#ffee00' } });
    expect(onChange).toHaveBeenLastCalledWith(11, 'kpiLabelColor', '#ffee00');
  });

  it('侧边栏唯一入口：数据页开启 KPI 并配字段，外观页配位置/字号；未开启 KPI 时外观页给一键开启引导', () => {
    const { rerender } = render(<MemoryRouter><PropertyPanel {...panelProps(kpiChart(), vi.fn())} tab="data" /></MemoryRouter>);
    expect(screen.getByLabelText('开启 KPI 主副行卡片')).toBeTruthy();
    expect(screen.getByLabelText('KPI主值列')).toBeTruthy();

    const onChange = vi.fn();
    rerender(<MemoryRouter><PropertyPanel {...panelProps(kpiChart({ kpi: undefined }), onChange)} tab="appearance" /></MemoryRouter>);
    expect(screen.queryByText('文字与数据位置（卡片内）')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '开启 KPI 主副行卡片以配置位置与字号' }));
    expect(onChange).toHaveBeenCalledWith(11, 'kpi', expect.objectContaining({ deltaLabel: 'vs previous period' }));
  });

  it('渲染器：valueFontSize / kpiLabelFontSize / kpiSubFontSize 三档字号与行高真实消费，默认保持存量 12px/16px', () => {
    renderKpi({ valueFontSize: 48, kpiLabelFontSize: 18, kpiSubFontSize: 16 });
    const valueDiv = screen.getByTestId('kpi-value').parentElement as HTMLElement;
    expect(valueDiv.style.fontSize).toBe('48px');
    expect(screen.getByTestId('kpi-label').style.fontSize).toBe('18px');
    expect(screen.getByTestId('kpi-label').style.lineHeight).toBe('24px');
    expect(screen.getByTestId('kpi-caption').style.fontSize).toBe('16px');
    expect(screen.getByTestId('kpi-caption').style.lineHeight).toBe('21px');

    cleanup();
    renderKpi({ kpi: { valueField: 'v', deltaField: 'd', caption: '在线占比 0.74%' } });
    expect(screen.getByTestId('kpi-label').style.fontSize).toBe('12px');
    expect(screen.getByTestId('kpi-label').style.lineHeight).toBe('16px');
    expect(screen.getByTestId('kpi-delta').style.fontSize).toBe('12px');
  });

  it('渲染器：副行字号同步作用于环比行与 caption', () => {
    render(
      <DashboardChart
        chartType="big_number_trend"
        data={{ columns: ['v', 'd'], rows: [{ v: 175, d: 3.1 }], unpaged: true }}
        config={{ kpiSubFontSize: 15, kpi: { valueField: 'v', deltaField: 'd' } }}
      />,
    );
    expect(screen.getByTestId('kpi-delta').style.fontSize).toBe('15px');
    expect(screen.getByTestId('kpi-delta').style.lineHeight).toBe('20px');
  });

  it('编辑器外观面板：三档字号滑块存在且键盘步进真实发出配置变更；未开启 KPI 时不露出位置字号组', () => {
    const onChange = vi.fn();
    const { rerender } = render(<PropertyPanel {...panelProps(kpiChart({ valueFontSize: 40, kpiLabelFontSize: 14 }), onChange)} />);
    expect(screen.getByText('字体大小（卡片内）')).toBeTruthy();

    const valueGroup = screen.getByLabelText('主值字号滑块');
    const valueThumb = valueGroup.querySelector('[role="slider"]') || valueGroup;
    fireEvent.keyDown(valueThumb, { key: 'ArrowRight' });
    expect(onChange).toHaveBeenCalledWith(11, 'valueFontSize', 41);

    const subGroup = screen.getByLabelText('副行字号滑块');
    const subThumb = subGroup.querySelector('[role="slider"]') || subGroup;
    fireEvent.keyDown(subThumb, { key: 'Home' });
    expect(onChange).toHaveBeenCalledWith(11, 'kpiSubFontSize', 10);

    const labelGroup = screen.getByLabelText('标签字号滑块');
    const labelThumb = labelGroup.querySelector('[role="slider"]') || labelGroup;
    fireEvent.keyDown(labelThumb, { key: 'ArrowRight' });
    expect(onChange).toHaveBeenCalledWith(11, 'kpiLabelFontSize', 15);

    rerender(<PropertyPanel {...panelProps(kpiChart({ kpi: undefined }), onChange)} />);
    expect(screen.queryByText('文字与数据位置（卡片内）')).toBeNull();
    expect(screen.queryByText('字体大小（卡片内）')).toBeNull();
  });
});
