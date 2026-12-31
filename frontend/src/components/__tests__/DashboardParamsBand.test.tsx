/**
 * 顶部参数带（遗留 params + 未被控件驱动的页面参数）的收口口径。
 *
 * 锁四件事（2026-11-10 用户反馈：那行"开始日期/结束日期"不是日期选择器、没有搜索/重置、
 * 编辑器里也看不见，本质是同一参数三处登记 + 顶栏那份被 pageParamValues 覆盖）：
 *  1. 画布控件已经驱动的键（含 `bind_param` 拆出的变量名）不得再长出第二个输入口；
 *  2. 声明的形状必须真的决定控件（date → 日期选择器，date_range → 起止两个日期框），
 *     不得"存了不生效"退化成文本框；
 *  3. 选择框没配候选值要显式说出来，不静默给一个能填但没意义的框；
 *  4. 这一带必须自带「搜索」「重置」，且重置走 store 的一份口径（两个命名空间一起清）；
 *  5. 标了 `readonly` 的看板参数（单 App 看板的分析对象）只呈现不开输入口，但值照旧进
 *     `pageParamValues` 参与取数 —— 「不给改」不等于「不下发」；
 *  6. 只剩只读常数时整带直接不出现：那一行改不了任何东西却带一套「搜索/重置」，
 *     与画布上的日期区间/站点/查询/重置重复（空承诺）。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { DashboardRuntimeParams } from '../DashboardParams';
import { uncontrolledParams, editableParamRows } from '@/lib/dashboardParamAssembly';
import { useDashboardStore } from '@/stores/dashboardStore';

const ID = 1793969443211;

function dashboard(over: Record<string, any> = {}) {
  return { id: ID, name: '异常上报', params: [], page_params: [], charts: [], filters: {}, ...over } as any;
}

function mount(dash: any) {
  useDashboardStore.setState({ currentId: dash.id, dashboards: [dash] as any, paramValues: {}, pageParamValues: {} });
  return render(<DashboardRuntimeParams dashboard={dash} />);
}

beforeEach(() => {
  useDashboardStore.setState({ currentId: null, dashboards: [], paramValues: {}, pageParamValues: {} } as any);
});

describe('顶部参数带', () => {
  it('控件已驱动 start_time/end_time 时整带不出现（不再有两套输入口）', () => {
    mount(dashboard({
      params: [{ name: 'start_time', type: 'string', label: '开始日期', default: '' },
               { name: 'end_time', type: 'string', label: '结束日期', default: '' }],
      page_params: [{ name: 'start_time', type: 'string', label: '开始日期', default: '' }],
      charts: [{ chart_type: 'widget_daterange', config: { paramKey: 'date_range', bind_param: 'start_time,end_time' } }],
    }));
    expect(screen.queryByLabelText('开始日期')).toBeNull();
    expect(screen.queryByRole('button', { name: /搜索/ })).toBeNull();
  });

  it('未驱动的日期参数渲染成日期选择器，不是文本框', () => {
    mount(dashboard({ params: [{ name: 'stat_date', type: 'date', label: '统计日期', default: '2026-11-01' }] }));
    const input = screen.getByLabelText('统计日期') as HTMLInputElement;
    expect(input).toBeInTheDocument();
    expect(input.type).toBe('date');
    expect(input.value).toBe('2026-11-01');
  });

  it('date_range 参数渲染起止两个日期框，值落 {start,end}', () => {
    mount(dashboard({ page_params: [{ name: 'window', type: 'date_range', label: '统计区间', default: '2026-10-01,2026-10-09' }] }));
    fireEvent.change(screen.getByLabelText('统计区间 起始日期'), { target: { value: '2026-10-05' } });
    expect(useDashboardStore.getState().pageParamValues.window).toEqual({ start: '2026-10-05', end: '2026-10-09' });
  });

  it('选择框没配候选值时显式说明，不给"看着能选其实是空"的框', () => {
    mount(dashboard({ params: [{ name: 'level', type: 'select', label: '级别', default: '', options: [] }] }));
    expect(screen.getByText(/未配置候选值/)).toBeInTheDocument();
  });

  it('遗留 params 与页面参数都未驱动时合成一行，两处各写各的命名空间', () => {
    mount(dashboard({
      params: [{ name: 'serial_number', type: 'string', label: '设备序列号', default: '' }],
      page_params: [{ name: 'region', type: 'string', label: '区域', default: '' }],
    }));
    fireEvent.change(screen.getByLabelText('设备序列号'), { target: { value: 'SN-1' } });
    fireEvent.change(screen.getByLabelText('区域'), { target: { value: '华东' } });
    expect(useDashboardStore.getState().paramValues.serial_number).toBe('SN-1');
    expect(useDashboardStore.getState().pageParamValues.region).toBe('华东');
  });

  it('带上有搜索与重置，重置按看板 id 走 store 的一份口径', () => {
    const reset = vi.spyOn(useDashboardStore.getState(), 'resetParams').mockResolvedValue(true);
    const refresh = vi.spyOn(useDashboardStore.getState(), 'refreshCharts').mockResolvedValue(true);
    mount(dashboard({ params: [{ name: 'stat_date', type: 'date', label: '统计日期', default: '' }] }));
    fireEvent.click(screen.getByRole('button', { name: /搜索/ }));
    fireEvent.click(screen.getByRole('button', { name: /重置/ }));
    expect(refresh).toHaveBeenCalledWith(ID);
    expect(reset).toHaveBeenCalledWith(ID);
  });

  it('大屏「筛选条件」入口与参数带共用同一判据（不开空面板）', () => {
    const dash = dashboard({
      params: [{ name: 'start_time', type: 'string', label: '开始日期', default: '' }],
      page_params: [{ name: 'start_time', type: 'string', label: '开始日期', default: '' }],
      charts: [{ chart_type: 'widget_daterange', config: { paramKey: 'date_range', bind_param: 'start_time' } }],
    });
    expect(uncontrolledParams(dash, dash.charts)).toEqual([]);
    // 同名登在两套里时只留 page 那一份（下发时 pageParamValues 赢，另一份是第二个死输入口）
    expect(uncontrolledParams(dash, []).map(r => `${r.via}:${r.param.name}`)).toEqual(['page:start_time']);
    // 入口存在与否看 editableParamRows（与组件内部同一函数），否则只剩只读常数时
    // 大屏会渲出一个点开是空的「筛选条件」按钮
    const onlyReadonly = dashboard({
      page_params: [{ name: 'app_code', type: 'string', label: '分析对象', default: 'HeyGearsIntegration', readonly: true }],
    });
    expect(uncontrolledParams(onlyReadonly, []).length).toBe(1);
    expect(editableParamRows(uncontrolledParams(onlyReadonly, []))).toEqual([]);
  });

  // 单 App 看板的 app_code：留一个能改的文本框等于允许“标题写着 A、图上算的是 B”。
  it('只读参数与可改参数并存时，只读那行渲成静态呈现（不是输入口）', () => {
    mount(dashboard({
      page_params: [
        { name: 'app_code', type: 'string', label: '分析对象', default: 'MeshCompare', readonly: true },
        { name: 'region', type: 'string', label: '区域', default: '' },
      ],
    }));
    const shown = screen.getByLabelText('分析对象');
    expect(shown.tagName).toBe('OUTPUT');
    expect(shown.textContent).toContain('MeshCompare');
    expect(screen.queryByRole('textbox', { name: '分析对象' })).toBeNull();
    // 同带里可改的那项照常（不能因为只读行把整带关掉）
    expect(screen.getByRole('textbox', { name: '区域' })).toBeTruthy();
  });

  it('只读参数没值时说出来（（未设置）），不留个看着像能填的空框', () => {
    mount(dashboard({
      page_params: [
        { name: 'app_code', type: 'string', label: '分析对象', default: '', readonly: true },
        { name: 'region', type: 'string', label: '区域', default: '' },
      ],
    }));
    expect(screen.getByLabelText('分析对象').textContent).toContain('（未设置）');
    expect(screen.queryByRole('textbox', { name: '分析对象' })).toBeNull();
  });

  // 用户拍板：单 App 看板详情里不要“分析对象 + 单独一套搜索/重置”那一行——
  // 画布已经有日期区间/站点/查询/重置，只读常数既改不了又占一行，按钮点了也不改变任何条件。
  it('只剩只读常数时整带不出现（没分析对象行，也没第二套搜索/重置），但值照旧下发', () => {
    const dash = dashboard({
      name: 'App·HeyGears',
      page_params: [
        { name: 'app_code', type: 'string', label: '分析对象', default: 'HeyGearsIntegration', readonly: true },
        { name: 'start_time', type: 'string', label: '开始日期', default: '' },
      ],
      // 日期区间控件已经驱动 start_time → 参数带里只剩只读的 app_code
      charts: [{ chart_type: 'widget_daterange', config: { paramKey: 'date_range', bind_param: 'start_time' } }],
    });
    useDashboardStore.setState({ dashboards: [dash] as any, currentId: null });
    useDashboardStore.getState().setCurrent(dash.id);
    render(<DashboardRuntimeParams dashboard={dash} />);
    expect(screen.queryByText('分析对象')).toBeNull();
    expect(screen.queryByRole('button', { name: /搜索/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /重置/ })).toBeNull();
    // 不显示 ≠ 不下发：取数仍按本看板的固定分析对象过滤
    expect(useDashboardStore.getState().pageParamValues.app_code).toBe('HeyGearsIntegration');
  });

  it('紧凑筛选栏：查询/重置/全部选项/窗口预设/更新时间真实生效并回调参数快照', async () => {
    const refresh = vi.spyOn(useDashboardStore.getState(), 'refreshCharts').mockResolvedValue(true);
    refresh.mockClear();
    const reset = vi.spyOn(useDashboardStore.getState(), 'resetParams').mockResolvedValue(true);
    reset.mockClear();
    const onParamsChange = vi.fn();
    const dash = dashboard({
      filters: { filterBar: { enabled: true, sticky: true, autoApply: false, subtitle: '数据每 15 分钟更新', showUpdatedAt: true } },
      params: [{ name: 'clinic_region', label: '区域', type: 'select', default: '', options: ['华东', '华南'] }],
      page_params: [{ name: 'time_window', label: '统计周期', type: 'date_range', default: '' }],
    });
    useDashboardStore.setState({ currentId: dash.id, dashboards: [dash] as any, paramValues: {}, pageParamValues: {} });
    render(<DashboardRuntimeParams dashboard={dash} onParamsChange={onParamsChange} />);

    expect(screen.getByTestId('dashboard-filter-bar')).toBeInTheDocument();
    expect(screen.getByText('数据每 15 分钟更新')).toBeInTheDocument();

    // 下拉含「全部」空值项且不会抛 Radix 空 value 错误
    fireEvent.click(screen.getByLabelText('区域'));
    expect(await screen.findByRole('option', { name: '全部' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('option', { name: '华东' }));
    expect(useDashboardStore.getState().paramValues.clinic_region).toBe('华东');
    expect(onParamsChange).toHaveBeenLastCalledWith(expect.objectContaining({ clinic_region: '华东' }));

    // 窗口预设选近 30 天 → 只写 {days:30}；手改起始日期 → 纯 {start,end}
    fireEvent.click(screen.getByLabelText('统计周期窗口预设'));
    fireEvent.click(await screen.findByRole('option', { name: '近 30 天' }));
    expect(useDashboardStore.getState().pageParamValues.time_window).toEqual({ days: 30 });
    fireEvent.change(screen.getByLabelText('统计周期 起始日期'), { target: { value: '2026-11-01' } });
    expect(useDashboardStore.getState().pageParamValues.time_window).toEqual({ start: '2026-11-01', end: '' });

    fireEvent.click(screen.getByRole('button', { name: /查询/ }));
    expect(await screen.findByTestId('filter-bar-updated-at')).toBeInTheDocument();
    expect(refresh).toHaveBeenCalledWith(ID);

    fireEvent.click(screen.getByRole('button', { name: /重置/ }));
    expect(reset).toHaveBeenCalledWith(ID);
    expect(onParamsChange).toHaveBeenCalled();
  });

  it('紧凑筛选栏 autoApply 防抖 400ms 只查一次；container=dropdown 不吸顶', () => {
    vi.useFakeTimers();
    try {
      const refresh = vi.spyOn(useDashboardStore.getState(), 'refreshCharts').mockResolvedValue(true);
      refresh.mockClear();
      const dash = dashboard({
        filters: { filterBar: { enabled: true, sticky: true, autoApply: true } },
        params: [{ name: 'kw', label: '诊所编码', type: 'string', default: '' }],
      });
      useDashboardStore.setState({ currentId: dash.id, dashboards: [dash] as any, paramValues: {}, pageParamValues: {} });
      render(<DashboardRuntimeParams dashboard={dash} container="dropdown" />);
      const bar = screen.getByTestId('dashboard-filter-bar');
      expect(bar.className).not.toContain('sticky');
      fireEvent.change(screen.getByLabelText('诊所编码'), { target: { value: 'C0' } });
      fireEvent.change(screen.getByLabelText('诊所编码'), { target: { value: 'C001' } });
      vi.advanceTimersByTime(399);
      expect(refresh).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      expect(refresh).toHaveBeenCalledTimes(1);
      expect(refresh).toHaveBeenCalledWith(ID);
    } finally {
      vi.useRealTimers();
    }
  });

  it('紧凑筛选栏 hiddenParams 只隐藏输入口不删参数，全隐藏时不渲染空壳栏', () => {
    const dash = dashboard({
      filters: { filterBar: { enabled: true, hiddenParams: ['region'], paramOrder: [] } },
      params: [
        { name: 'time_window', label: '统计周期', type: 'date', default: '2026-11-01' },
        { name: 'region', label: '区域', type: 'string', default: '华东' },
      ],
    });
    useDashboardStore.setState({ currentId: dash.id, dashboards: [dash] as any, paramValues: {}, pageParamValues: {} });
    const { rerender } = render(<DashboardRuntimeParams dashboard={dash} />);
    expect(screen.queryByLabelText('区域')).toBeNull();
    expect(screen.getByLabelText('统计周期')).toBeInTheDocument();

    const allHidden = { ...dash, filters: { filterBar: { enabled: true, hiddenParams: ['region', 'time_window'] } } };
    rerender(<DashboardRuntimeParams dashboard={allHidden} />);
    expect(screen.queryByTestId('dashboard-filter-bar')).toBeNull();
  });

  it('紧凑筛选栏 paramOrder 调整渲染顺序，未列入项保持原顺序排后', () => {
    const dash = dashboard({
      filters: { filterBar: { enabled: true, paramOrder: ['c'] } },
      params: [
        { name: 'a', label: '参数甲', type: 'string', default: '' },
        { name: 'b', label: '参数乙', type: 'string', default: '' },
        { name: 'c', label: '参数丙', type: 'string', default: '' },
      ],
    });
    useDashboardStore.setState({ currentId: dash.id, dashboards: [dash] as any, paramValues: {}, pageParamValues: {} });
    render(<DashboardRuntimeParams dashboard={dash} />);
    const text = screen.getByTestId('dashboard-filter-bar').textContent || '';
    expect(text.indexOf('参数丙')).toBeLessThan(text.indexOf('参数甲'));
    expect(text.indexOf('参数甲')).toBeLessThan(text.indexOf('参数乙'));
  });

  it('preview 模式：不要求 currentId 匹配，改值/查询/重置只走 preview 回调不碰运行态 store 取数', async () => {
    const refresh = vi.spyOn(useDashboardStore.getState(), 'refreshCharts');
    const reset = vi.spyOn(useDashboardStore.getState(), 'resetParams');
    refresh.mockClear();
    reset.mockClear();
    const dash = dashboard({
      filters: { filterBar: { enabled: true, autoApply: false, subtitle: '预览测试', hiddenParams: [], paramOrder: [] } },
      page_params: [{ name: 'region', label: '区域', type: 'string', default: '华北' }],
    });
    useDashboardStore.setState({ currentId: null, dashboards: [], paramValues: {}, pageParamValues: {} });
    const onChange = vi.fn();
    render(<DashboardRuntimeParams dashboard={dash} preview={{ values: {}, onChange }} />);

    expect(screen.getByTestId('dashboard-filter-bar')).toBeInTheDocument();
    expect(screen.getByTestId('filter-bar-preview-tag')).toHaveTextContent('预览（不取数）');

    fireEvent.change(screen.getByLabelText('区域'), { target: { value: '华东' } });
    expect(onChange).toHaveBeenLastCalledWith({ region: '华东' });
    expect(useDashboardStore.getState().pageParamValues.region).toBeUndefined();

    fireEvent.click(screen.getByRole('button', { name: /查询/ }));
    expect(await screen.findByTestId('filter-bar-updated-at')).toBeInTheDocument();
    expect(refresh).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /重置/ }));
    expect(onChange).toHaveBeenLastCalledWith({});
    expect(reset).not.toHaveBeenCalled();
  });

  it('筛选栏样式/布局/按钮显隐与文案旋钮真实落到 DOM（紧凑与默认两分支同源）', () => {
    const dash = dashboard({
      filters: { filterBar: {
        enabled: true, backgroundColor: '#0f2a5c', textColor: '#ffffff', labelColor: '#fde68a',
        paddingX: 32, paddingY: 18, controlHeight: 40, controlWidth: 200, fontSize: 14, gap: 24,
        align: 'center', wrap: 'nowrap', borderRadius: 12, showBorder: false,
        showQueryButton: true, queryLabel: '立即统计', showResetButton: false,
      } },
      params: [{ name: 'region', label: '区域', type: 'select', default: '', options: ['华东'] }],
    });
    useDashboardStore.setState({ currentId: dash.id, dashboards: [dash] as any, paramValues: {}, pageParamValues: {} });
    const { rerender } = render(<DashboardRuntimeParams dashboard={dash} />);

    const bar = screen.getByTestId('dashboard-filter-bar');
    expect(bar.style.background).toContain('15, 42, 92');
    expect(bar.style.color).toContain('255, 255, 255');
    expect(bar.style.paddingLeft).toBe('32px');
    expect(bar.style.paddingTop).toBe('18px');
    expect(bar.style.columnGap).toBe('24px');
    expect(bar.style.borderRadius).toBe('12px');
    expect(bar.style.borderBottomWidth).toBe('0px');
    expect(bar.style.justifyContent).toBe('center');
    expect(bar.className).toContain('flex-nowrap');

    const labelSpan = screen.getByLabelText('区域').parentElement!.querySelector('span')!;
    expect(labelSpan.style.color).toContain('253, 230, 138');
    const trigger = screen.getByLabelText('区域') as HTMLElement;
    expect(trigger.style.height).toBe('40px');
    expect(trigger.style.width).toBe('200px');
    expect(trigger.style.fontSize).toBe('14px');

    expect(screen.getByRole('button', { name: '立即统计' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /重置/ })).toBeNull();

    // 关闭紧凑开关走默认参数带，样式与按钮文案同样生效
    const classic = { ...dash, filters: { filterBar: { ...dash.filters.filterBar, enabled: false } } };
    rerender(<DashboardRuntimeParams dashboard={classic} />);
    expect(screen.getByTestId('dashboard-param-bar')).toBeInTheDocument();
    expect(screen.queryByTestId('dashboard-filter-bar')).toBeNull();
    expect(screen.getByRole('button', { name: '立即统计' })).toBeInTheDocument();
  });

  it('visible=false 运行态隐藏、dropdown 浮层仍可用；编辑器 preview 给可点击占位与点选回调', () => {
    const onSelect = vi.fn();
    const dash = dashboard({
      filters: { pageHeader: { subtitle: '页头副标题' }, filterBar: { enabled: true, subtitle: '', visible: false } },
      params: [{ name: 'region', label: '区域', type: 'string', default: '' }],
    });
    useDashboardStore.setState({ currentId: dash.id, dashboards: [dash] as any, paramValues: {}, pageParamValues: {} });
    render(<DashboardRuntimeParams dashboard={dash} />);
    expect(screen.queryByTestId('dashboard-filter-bar')).toBeNull();

    const { rerender } = render(<DashboardRuntimeParams dashboard={dash} container="dropdown" />);
    expect(screen.getByTestId('dashboard-filter-bar')).toBeInTheDocument();
    expect(screen.queryByText('页头副标题')).toBeNull();

    rerender(<DashboardRuntimeParams dashboard={dash} preview={{ values: {}, onChange: () => {}, selected: true, onSelect }} />);
    const placeholder = screen.getByTestId('dashboard-filter-bar-placeholder');
    fireEvent.click(placeholder);
    expect(onSelect).toHaveBeenCalledTimes(1);

    const visibleDash = { ...dash, filters: { pageHeader: { subtitle: '页头副标题' }, filterBar: { enabled: true, subtitle: '' } } };
    rerender(<DashboardRuntimeParams dashboard={visibleDash} preview={{ values: {}, onChange: () => {}, selected: true, onSelect }} />);
    const bar = screen.getByTestId('dashboard-filter-bar');
    expect(bar.getAttribute('data-selected')).toBe('true');
    expect(screen.getByTestId('filter-bar-selected-tag')).toBeInTheDocument();
    expect(screen.queryByText('页头副标题')).toBeNull();
    fireEvent.click(bar);
    expect(onSelect).toHaveBeenCalledTimes(2);
  });

  it('参数全被画布控件驱动时：编辑器预览仍实时应用样式与说明文字，查看页运行态不渲染', () => {
    const onSelect = vi.fn();
    const base = dashboard({
      filters: { filterBar: { enabled: false, subtitle: '初始说明', backgroundColor: '#112233', borderRadius: 8 } },
      params: [{ name: 'device_no', label: '设备号', type: 'string', default: '' }],
      charts: [{ id: 1, chart_type: 'widget_input', config: { paramKey: 'device_no' } }],
    } as any);
    useDashboardStore.setState({ currentId: base.id, dashboards: [base] as any, paramValues: {}, pageParamValues: {} });

    // 查看页运行态：参数全由画布控件驱动 → 不渲染顶部参数条（行为零变化）
    const { unmount } = render(<DashboardRuntimeParams dashboard={base} />);
    expect(screen.queryByTestId('dashboard-param-bar')).toBeNull();
    unmount();

    // 编辑器预览：有编辑态提示，同时真实筛选栏照常渲染并应用样式与说明文字
    const { rerender } = render(<DashboardRuntimeParams dashboard={base} container="dropdown"
      preview={{ values: {}, onChange: () => {}, selected: true, onSelect }} />);
    const notice = screen.getByTestId('dashboard-filter-bar-placeholder');
    expect(notice.textContent).toContain('暂无可编辑参数');
    const bar = screen.getByTestId('dashboard-param-bar');
    expect(bar.style.background).toContain('rgb(17, 34, 51)');
    expect(bar.style.borderRadius).toBe('8px');
    expect(screen.getByText('初始说明')).toBeTruthy();

    // 修改说明文字、背景色与紧凑开关后 rerender 立即反映
    const next = { ...base, filters: { filterBar: { enabled: true, subtitle: '新说明文字', backgroundColor: '#445566' } } };
    fireEvent.click(notice);
    expect(onSelect).toHaveBeenCalledTimes(1);
    rerender(<DashboardRuntimeParams dashboard={next} container="dropdown"
      preview={{ values: {}, onChange: () => {} }} />);
    expect(screen.queryByTestId('dashboard-param-bar')).toBeNull();
    const compactBar = screen.getByTestId('dashboard-filter-bar');
    expect(compactBar.style.background).toContain('rgb(68, 85, 102)');
    expect(screen.getByText('新说明文字')).toBeTruthy();
  });
});
