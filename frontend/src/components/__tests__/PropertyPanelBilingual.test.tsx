/**
 * 说明卡（widget_label）双语输入位（plan §P6：图表标题与说明卡）。
 *
 * 判据：
 *  - 英文 textarea 存在（`data-testid="note-content-en"`），中文事实源走 `config.content`；
 *  - 编辑 English 只上送 `onWidgetI18nChange(id, 'content', en)`，**不动中文列**；
 *  - `chart.i18n.config['en-US'].content` 是英文输入的回填口（后端 localize_display 已展开的覆盖层）。
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import PropertyPanel from '../editor/PropertyPanel';

const widgetLabel = (over: any = {}) => ({
  id: 21, name: '说明卡', chart_type: 'widget_label',
  config: { content: '本看板只读，数据每 5 分钟刷新' },
  position: { x: 0, y: 0, w: 300, h: 60 },
  ...over,
});

function panelProps(chart: any, extra: Record<string, any> = {}) {
  return {
    isOpen: true, onClose: () => {}, selectedChart: chart, selectedElementType: 'control' as const,
    canvasSize: { width: 1920, height: 1080 }, setCanvasSize: () => {}, canvasBgColor: '', setCanvasBgColor: () => {},
    gridSize: 20, setGridSize: () => {}, scale: 1, setScale: () => {}, allCharts: [chart],
    isNewChart: () => false, onPropertyChange: () => {}, onPositionChange: () => {},
    onWidgetConfigChange: () => {}, onWidgetI18nChange: () => {}, onDelete: () => {}, onChartConfig: () => {},
    tab: 'data', onTab: () => {}, ...extra,
  };
}

describe('说明卡 · 双语输入位', () => {
  it('存在 English textarea，回填 chart.i18n.config.en-US.content', () => {
    const chart = widgetLabel({ i18n: { config: { 'en-US': { content: 'Read-only dashboard' } } } });
    render(<PropertyPanel {...panelProps(chart)} />);
    const en = screen.getByTestId('note-content-en') as HTMLTextAreaElement;
    expect(en.value).toBe('Read-only dashboard');
    // 中文输入位仍是事实源
    expect(screen.getByDisplayValue('本看板只读，数据每 5 分钟刷新')).toBeTruthy();
  });

  it('编辑 English 只回调 onWidgetI18nChange，不动中文事实源', () => {
    const chart = widgetLabel();
    const onCfg = vi.fn();
    const onI18n = vi.fn();
    render(<PropertyPanel {...panelProps(chart, { onWidgetConfigChange: onCfg, onWidgetI18nChange: onI18n })} />);
    fireEvent.change(screen.getByTestId('note-content-en'), { target: { value: 'Refreshed every 5 min' } });
    expect(onI18n).toHaveBeenCalledWith(chart.id, 'content', 'Refreshed every 5 min');
    // 中文事实源未被写：onWidgetConfigChange 一次都没被 English 输入触发
    expect(onCfg).not.toHaveBeenCalled();
  });

  it('英文界面下中文说明卡读 config_zh 而非已被本地化成英文的 config.content', () => {
    const chart = widgetLabel({
      config: { content: 'This dashboard is read-only' },
      config_zh: { content: '本看板只读，数据每 5 分钟刷新' },
      i18n: { config: { 'en-US': { content: 'This dashboard is read-only' } } },
    });
    render(<PropertyPanel {...panelProps(chart)} />);
    expect(screen.getByDisplayValue('本看板只读，数据每 5 分钟刷新')).toBeTruthy();
    expect(screen.getByTestId('note-content-en').getAttribute('value') ?? (screen.getByTestId('note-content-en') as HTMLTextAreaElement).value)
      .toBe('This dashboard is read-only');
  });
});

describe('图表名称与控件英文就地输入位', () => {
  it('英文名称回填 i18n.name[en-US]，编辑优先回调 onNameI18nChange', () => {
    const chart = widgetLabel({
      name: '说明卡 EN', name_zh: '说明卡',
      i18n: { name: { 'en-US': 'Note card' } },
    });
    const onNameI18n = vi.fn();
    const onProp = vi.fn();
    render(<PropertyPanel {...panelProps(chart, { onNameI18nChange: onNameI18n, onPropertyChange: onProp })} />);
    // 中文名称输入框回填 name_zh
    expect(screen.getByDisplayValue('说明卡')).toBeTruthy();
    const nameEn = screen.getByTestId('chart-name-en') as HTMLInputElement;
    expect(nameEn.value).toBe('Note card');
    fireEvent.change(nameEn, { target: { value: 'New note card' } });
    expect(onNameI18n).toHaveBeenCalledWith(chart.id, 'New note card');
    expect(onProp).not.toHaveBeenCalled();
  });

  it('未传 onNameI18nChange 时回退 onPropertyChange(id, "i18n", 合并后 blob) 且不丢其它译文', () => {
    const chart = widgetLabel({
      i18n: { name: { 'en-US': 'Old' }, config: { 'en-US': { title: 'Keep me' } } },
    });
    const onProp = vi.fn();
    render(<PropertyPanel {...panelProps(chart, { onPropertyChange: onProp })} />);
    fireEvent.change(screen.getByTestId('chart-name-en'), { target: { value: 'New' } });
    expect(onProp).toHaveBeenCalledWith(chart.id, 'i18n', {
      name: { 'en-US': 'New' }, config: { 'en-US': { title: 'Keep me' } },
    });
  });

  it('控件英文 label / placeholder 读写 i18n.config.en-US 对应键，清空传空串', () => {
    const chart = widgetLabel({
      chart_type: 'widget_input',
      config: { label: '地区', placeholder: '请选择地区' },
      config_zh: { label: '地区', placeholder: '请选择地区' },
      i18n: { config: { 'en-US': { label: 'Region', placeholder: 'Select region' } } },
    });
    const onI18n = vi.fn();
    render(<PropertyPanel {...panelProps(chart, { onWidgetI18nChange: onI18n })} />);
    expect(screen.getByDisplayValue('地区')).toBeTruthy();
    const labelEn = screen.getByTestId('widget-label-en') as HTMLInputElement;
    expect(labelEn.value).toBe('Region');
    fireEvent.change(labelEn, { target: { value: '' } });
    expect(onI18n).toHaveBeenCalledWith(chart.id, 'label', '');
    const phEn = screen.getByTestId('widget-placeholder-en') as HTMLInputElement;
    expect(phEn.value).toBe('Select region');
    fireEvent.change(phEn, { target: { value: 'Choose region' } });
    expect(onI18n).toHaveBeenCalledWith(chart.id, 'placeholder', 'Choose region');
  });
});
