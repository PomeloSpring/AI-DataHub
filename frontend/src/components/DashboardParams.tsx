/**
 * 看板参数（遗留 `params` + 未被控件驱动的 `page_params`）在浏览页/大屏的渲染带。
 *
 * 2026-11-10 收口两件事：
 *  1. **同一参数只有一个输入口**。画布控件已经驱动的键（`paramKey` 与 `bind_param`
 *     拆出的变量名都算）不再在这里重复渲染。过去只给页面参数带做了去重，遗留
 *     `params` 带照样渲一份，而下发时 `{...paramValues, ...pageParamValues}` 会让
 *     顶栏那份被覆盖 —— 用户看到的是"能填但不起作用"的死输入口（空承诺）。
 *  2. **类型必须真的决定控件**。`date` 给日期选择器、`date_range` 给起止两个日期
 *     选择器、`select` 给选择框（没配候选值就显式说出来，不静默退成文本框）。
 *     历史缺陷：`type` 存了但渲染不生效（string 与 text 两套词汇并存，日期被当文本填）。
 */
import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { Search, RotateCcw, Lock } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { useDashboardStore, type Dashboard, type DashboardParam, type PageParam } from '../stores/dashboardStore';
import { editableParamRows, placeholderOfShape, shapeOfParam, uncontrolledParams } from '@/lib/dashboardParamAssembly';
import { filterBarConfigOf, filterBarParamRows } from '@/lib/dashboardDesign';
import {
  ALL_PARAM_VALUE, CUSTOM_WINDOW_PRESET, DEFAULT_WINDOW_PRESET, TIME_WINDOW_PRESETS,
  fromSelectParamValue, presetKeyForWindow, toSelectParamValue, windowValueForPreset,
} from '@/lib/paramQuery';

type AnyParam = DashboardParam | PageParam;

/** 日期区间值归一：控件给对象、历史默认值给 "a,b" 文本，两处读同一份 */
export function rangeOf(value: any): { start: string; end: string } {
  if (value && typeof value === 'object') return { start: String(value.start ?? ''), end: String(value.end ?? '') };
  if (typeof value === 'string' && value.includes(',')) {
    const [start, end] = value.split(',');
    return { start: (start || '').trim(), end: (end || '').trim() };
  }
  return { start: '', end: '' };
}

/** 一个参数按声明形状渲染出的输入口（选择框/日期选择器/数字/文本），值仍以内部键存 */
export function ParamField({ param, value, onChange, filterBarMode = false, fieldStyle }: {
  param: AnyParam; value: any; onChange: (value: any) => void;
  /** 紧凑筛选栏模式：select 带「全部」空值项；时间窗带快捷预设，手选日期只产出 {start, end} */
  filterBarMode?: boolean;
  /** 顶部筛选栏面板的尺寸/字号/统一宽度（内联样式覆盖 h-8/text-xs/w-* 默认值） */
  fieldStyle?: CSSProperties;
}) {
  const { t } = useTranslation(['dashboard']);
  const shape = shapeOfParam(param);
  // 看板级常数（如单 App 看板的 app_code）：只呈现不给输入口。
  // 留一个能改的框等于允许“标题写着 A、图上算的是 B”，那比不给这个参数更糟。
  if ((param as PageParam).readonly) {
    return <output title={t('params.readonlyTitle')} style={fieldStyle}
      className="inline-flex h-8 max-w-[16rem] items-center gap-1 truncate rounded-md border bg-muted/40 px-2 text-xs text-muted-foreground">
      <Lock aria-hidden className="h-3 w-3 shrink-0" />
      <span className="truncate">{String(value ?? '') || t('params.unset')}</span>
    </output>;
  }
  // 日期区间的预设下拉保持紧凑宽，起止日期框统一受 controlWidth 约束（不低于 120px 可读宽）
  const rangeDateStyle: CSSProperties | undefined = fieldStyle?.width
    ? { ...fieldStyle, width: Math.max(120, Number(fieldStyle.width)) }
    : fieldStyle;
  // 占位文案与画布控件同源（“动作 + 业务名”），本参数显式配的 placeholder 优先
  const placeholder = (param as DashboardParam).placeholder || placeholderOfShape(shape, param.label || param.name);
  const options = (param as DashboardParam).options || (param as PageParam).options || [];

  if (shape === 'date_range') {
    const { start, end } = rangeOf(value);
    const label = param.label || param.name;
    return <span className="flex flex-wrap items-center gap-1">
      {filterBarMode && (() => {
        const presetKey = presetKeyForWindow(value);
        const isKnown = presetKey === DEFAULT_WINDOW_PRESET || presetKey === CUSTOM_WINDOW_PRESET
          || TIME_WINDOW_PRESETS.some(p => p.key === presetKey) || presetKey.startsWith('days:');
        return <Select value={isKnown ? presetKey : DEFAULT_WINDOW_PRESET} onValueChange={key => {
          const next = windowValueForPreset(key);
          if (next !== undefined) onChange(next);
        }}>
          <SelectTrigger aria-label={`${label}窗口预设`} className="h-8 w-[116px] text-xs"
            style={fieldStyle ? { height: fieldStyle.height, fontSize: fieldStyle.fontSize } : undefined}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={DEFAULT_WINDOW_PRESET} className="text-xs">默认窗口</SelectItem>
            {TIME_WINDOW_PRESETS.map(p => <SelectItem key={p.key} value={p.key} className="text-xs">{p.label}</SelectItem>)}
            <SelectItem value={CUSTOM_WINDOW_PRESET} className="text-xs">自定义区间</SelectItem>
          </SelectContent>
        </Select>;
      })()}
      <Input aria-label={t('params.startAria', { label })} type="date" className={`h-8 ${filterBarMode ? 'w-[124px]' : 'w-[132px]'} text-xs`}
        style={rangeDateStyle} value={start} onChange={e => onChange({ start: e.target.value, end: rangeOf(value).end })} />
      <span className="text-xs text-muted-foreground">~</span>
      <Input aria-label={t('params.endAria', { label })} type="date" className={`h-8 ${filterBarMode ? 'w-[124px]' : 'w-[132px]'} text-xs`}
        style={rangeDateStyle} value={end} onChange={e => onChange({ start: rangeOf(value).start, end: e.target.value })} />
    </span>;
  }
  if (shape === 'date') {
    return <Input aria-label={param.label || param.name} type="date" className="h-8 w-[140px] text-xs" style={fieldStyle}
      value={String(value ?? '')} onChange={e => onChange(e.target.value)} />;
  }
  if (shape === 'number') {
    return <Input aria-label={param.label || param.name} type="number" className="h-8 w-[120px] text-xs" style={fieldStyle}
      value={String(value ?? '')} placeholder={placeholder} onChange={e => onChange(e.target.value)} />;
  }
  if (shape === 'select') {
    if (filterBarMode) {
      const opts = Array.from(new Set(options.map(String).filter(Boolean)));
      const cur = value === undefined || value === null ? '' : String(value);
      if (cur && !opts.includes(cur)) opts.push(cur);
      return <Select value={toSelectParamValue(value)} onValueChange={v => onChange(fromSelectParamValue(v))}>
        <SelectTrigger aria-label={param.label || param.name} className="h-8 w-[140px] text-xs" style={fieldStyle}>
          <SelectValue placeholder={placeholder} />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL_PARAM_VALUE} className="text-xs">全部</SelectItem>
          {opts.map(opt => <SelectItem key={opt} value={opt} className="text-xs">{opt}</SelectItem>)}
        </SelectContent>
      </Select>;
    }
    // 没配候选值的选择框等于"看着能选、点开是空的"，必须说出来而不是退成文本框
    if (!options.length) return <span className="flex items-center gap-1">
      <Select value={String(value ?? '') || undefined} onValueChange={onChange}>
        <SelectTrigger aria-label={param.label || param.name} className="h-8 w-[140px] text-xs" style={fieldStyle}>
          <SelectValue placeholder={t('params.noOptions')} />
        </SelectTrigger>
        <SelectContent />
      </Select>
      <span className="text-[10px] text-amber-600 dark:text-amber-500">{t('params.noOptionsHint')}</span>
    </span>;
    return <Select value={String(value ?? '')} onValueChange={onChange}>
      <SelectTrigger aria-label={param.label || param.name} className="h-8 w-[140px] text-xs" style={fieldStyle}>
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent>
        {options.map(opt => <SelectItem key={opt} value={opt} className="text-xs">{opt}</SelectItem>)}
      </SelectContent>
    </Select>;
  }
  return <Input aria-label={param.label || param.name} type="text" className="h-8 w-[140px] text-xs" style={fieldStyle}
    value={String(value ?? '')} placeholder={placeholder} onChange={e => onChange(e.target.value)} />;
}

/**
 * 运行期参数带：只渲染没有被画布控件驱动的参数。
 * 两套命名空间合并成一行（一行两带是历史遗留，用户无法判断以哪个为准）。
 */
export function DashboardRuntimeParams({ dashboard, onParamsChange, container = 'page', preview }: {
  dashboard: Dashboard;
  /** 参数变更回调（嵌入页同步 URL `?params=` / 回传宿主）；值为当前合并后的参数快照 */
  onParamsChange?: (values: Record<string, any>) => void;
  /** 放在大屏下拉浮层里时不吸顶 */
  container?: 'page' | 'dropdown';
  /**
   * 编辑器预览模式：复用同一渲染分支做所见即所得，但值存本地 preview.values，
   * 不要求 dashboardStore.currentId 匹配，也不触发取数（避免改布局时打数据源）。
   */
  preview?: {
    values: Record<string, any>;
    onChange: (next: Record<string, any>) => void;
    /** 编辑器主画布传入：支持点选筛选栏联动右侧属性面板（预览弹窗不传，避免误出选中框） */
    selected?: boolean;
    onSelect?: () => void;
  };
}) {
  const { t } = useTranslation(['dashboard', 'common']);
  const { paramValues, pageParamValues, setParamValue, setPageParamValue, currentId } = useDashboardStore();
  const resetParams = useDashboardStore(s => s.resetParams);
  const refreshCharts = useDashboardStore(s => s.refreshCharts);
  const charts = useDashboardStore(s => s.dashboards.find(d => d.id === dashboard.id)?.charts);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const autoTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const filterBar = filterBarConfigOf(dashboard.filters);

  useEffect(() => () => {
    if (autoTimer.current) clearTimeout(autoTimer.current);
  }, []);

  if (!preview && currentId !== dashboard.id) return null;

  // 同一个参数只有一个输入口：画布控件（paramKey / bind_param）已驱动的键不再重复渲染，
  // 两套命名空间合并成一行（一行两带是历史遗留，用户无法判断以哪个为准）
  const rows = uncontrolledParams(dashboard, preview ? (dashboard.charts || []) : (charts || []));
  const compact = filterBar.enabled;
  const barRows = filterBarParamRows(rows, filterBar);
  // 运行态（查看页/嵌入页）：隐藏筛选栏或只剩只读常数/可编辑项全隐藏时不渲染空壳；
  // 大屏下拉浮层（container=dropdown）不受 visible 影响，避免连「筛选条件」面板也打不开。
  // 编辑器 preview 态：隐藏或无可见参数时渲染可点击占位，保证藏了之后一定能点回来改。
  if (!preview) {
    if (!filterBar.visible && container !== 'dropdown') return null;
    if (!editableParamRows(rows).length || !editableParamRows(barRows).length) return null;
  }
  // 编辑器 preview：隐藏或参数全被画布控件驱动时，也必须照常渲染真实筛选栏（背景/字号/圆角/说明文字/按钮等全部样式实时可见），
  // 同时在栏上方给出编辑态规则提示（说明查看页为何不显示），不能用一条不吃样式的裸占位条替代预览。
  const previewNotice = !preview ? null
    : !filterBar.visible
      ? '已设为「隐藏」：查看页/嵌入页不显示筛选栏（下方为样式预览）'
      : !editableParamRows(rows).length
        ? '暂无可编辑参数（参数未添加、已由画布控件驱动或全部为只读常数）：查看页不显示此栏，可在「参数管理」添加顶部参数'
        : !editableParamRows(barRows).length
          ? '可编辑参数已全部隐藏：查看页/嵌入页不显示筛选栏'
          : null;
  const noticeClickable = !!preview?.onSelect;
  const noticeEl = previewNotice ? (
    <div data-testid="dashboard-filter-bar-placeholder"
      role={noticeClickable ? 'button' : undefined} tabIndex={noticeClickable ? 0 : undefined}
      data-selected={preview?.selected || undefined}
      onClick={e => { e.stopPropagation(); preview?.onSelect?.(); }}
      onKeyDown={noticeClickable ? e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.stopPropagation(); preview?.onSelect?.(); } } : undefined}
      className={`flex items-center gap-2 border-b border-dashed bg-muted/60 px-4 py-1.5 text-xs text-muted-foreground ${noticeClickable ? 'cursor-pointer hover:bg-muted' : ''} ${preview?.selected ? 'ring-2 ring-inset ring-primary' : ''}`}>
      <span className="font-medium text-foreground">编辑态提示</span>
      <span>{previewNotice}</span>
      {noticeClickable && <span className="ml-auto text-[11px] text-primary">点击调整</span>}
    </div>
  ) : null;

  const valueOf = (param: AnyParam, via: 'param' | 'page') => {
    if (preview) return preview.values[param.name] !== undefined ? preview.values[param.name] : (param.default ?? '');
    return via === 'param'
      ? (paramValues[param.name] ?? param.default ?? '')
      : (pageParamValues[param.name] ?? param.default ?? '');
  };
  const previewChange = (name: string, v: any) => {
    if (preview) preview.onChange({ ...preview.values, [name]: v });
  };

  // 共享样式计算：默认值与历史 Tailwind 类（px-4 py-2.5 / py-2、gap-x-4 gap-y-2、控件 h-8 text-xs）一致
  const padY = filterBar.paddingY ?? (compact ? 10 : 8);
  const barStyle: CSSProperties = {
    background: filterBar.backgroundColor || undefined,
    color: filterBar.textColor || undefined,
    paddingLeft: filterBar.paddingX,
    paddingRight: filterBar.paddingX,
    paddingTop: padY,
    paddingBottom: padY,
    fontSize: filterBar.fontSize,
    columnGap: filterBar.gap,
    rowGap: 8,
    borderBottomWidth: filterBar.showBorder ? undefined : 0,
    borderBottomColor: filterBar.borderColor || undefined,
    borderRadius: filterBar.borderRadius || undefined,
    justifyContent: filterBar.align === 'between' ? undefined : ({ left: 'flex-start', center: 'center', right: 'flex-end' } as const)[filterBar.align],
  };
  const fieldStyle: CSSProperties = {
    height: filterBar.controlHeight,
    fontSize: filterBar.fontSize,
    ...(filterBar.controlWidth ? { width: filterBar.controlWidth } : {}),
  };
  const labelStyle: CSSProperties = {
    color: filterBar.labelColor || filterBar.textColor || undefined,
    fontSize: filterBar.fontSize,
  };
  const subtitleStyle: CSSProperties = { color: filterBar.textColor || undefined, fontSize: filterBar.fontSize };
  const buttonStyle: CSSProperties = { height: filterBar.controlHeight, fontSize: filterBar.fontSize };
  const wrapClass = filterBar.wrap === 'nowrap' ? 'flex-nowrap overflow-x-auto' : 'flex-wrap';
  const selectedClass = preview?.selected ? 'ring-2 ring-inset ring-primary' : '';
  const clickableClass = preview?.onSelect ? 'cursor-default' : '';
  const onBarClick = preview?.onSelect ? () => preview.onSelect?.() : undefined;
  const hasExplicitSubtitle = !!dashboard.filters?.filterBar
    && typeof dashboard.filters.filterBar === 'object'
    && 'subtitle' in dashboard.filters.filterBar;

  if (compact) {
    const emitParams = () => {
      if (!onParamsChange) return;
      const st = useDashboardStore.getState();
      onParamsChange({ ...st.paramValues, ...st.pageParamValues });
    };
    const runQuery = async () => {
      if (preview) { setUpdatedAt(Date.now()); return true; }
      const ok = await refreshCharts(dashboard.id);
      if (ok) setUpdatedAt(Date.now());
      return ok;
    };
    const handleFieldChange = (via: 'param' | 'page', name: string, v: any) => {
      if (preview) previewChange(name, v);
      else {
        (via === 'param' ? setParamValue : setPageParamValue)(name, v);
        emitParams();
      }
      if (filterBar.autoApply) {
        if (autoTimer.current) clearTimeout(autoTimer.current);
        autoTimer.current = setTimeout(() => { autoTimer.current = null; void runQuery(); }, 400);
      }
    };
    const handleReset = async () => {
      if (autoTimer.current) { clearTimeout(autoTimer.current); autoTimer.current = null; }
      if (preview) preview.onChange({});
      else {
        await resetParams(dashboard.id);
        emitParams();
      }
      setUpdatedAt(Date.now());
    };
    const sticky = filterBar.sticky && container !== 'dropdown';
    return (
      <>
      {noticeEl}
      <div data-testid="dashboard-filter-bar" style={barStyle}
        data-selected={preview?.selected || undefined} onClick={onBarClick}
        className={`flex ${wrapClass} items-center border-b bg-card ${sticky ? 'sticky top-0 z-20 shadow-sm' : ''} ${selectedClass} ${clickableClass}`}>
        {filterBar.subtitle && <span className="mr-1 whitespace-nowrap font-medium text-foreground" style={subtitleStyle}>{filterBar.subtitle}</span>}
        {barRows.map(({ param, via }) => {
          const value = valueOf(param, via);
          return <label key={`${via}:${param.name}`} className="flex items-center gap-1.5 text-xs">
            <span className="whitespace-nowrap text-muted-foreground" style={labelStyle}>{param.label || param.name}</span>
            <ParamField param={param} value={value} filterBarMode fieldStyle={fieldStyle}
              onChange={v => handleFieldChange(via, param.name, v)} />
          </label>;
        })}
        <span className={`${filterBar.align === 'between' ? 'ml-auto ' : ''}flex items-center gap-2`}>
          {preview && <span data-testid="filter-bar-preview-tag" title="编辑预览：演示筛选栏布局与交互，保存后到查看页/嵌入页按参数取数" className="text-[10px] text-muted-foreground">预览（不取数）</span>}
          {preview?.selected && <span data-testid="filter-bar-selected-tag" className="rounded bg-primary/10 px-1.5 py-0.5 text-[10px] text-primary">筛选栏编辑中</span>}
          {filterBar.showUpdatedAt && updatedAt && (
            <span data-testid="filter-bar-updated-at" className="text-[11px] text-muted-foreground">
              更新于 {new Date(updatedAt).toLocaleTimeString('zh-CN', { hour12: false })}
            </span>
          )}
          {filterBar.showQueryButton && (
            <Button size="sm" className="h-8 text-xs" style={buttonStyle} onClick={() => void runQuery()}>
              <Search className="mr-1 h-3.5 w-3.5" />{filterBar.queryLabel || '查询'}
            </Button>
          )}
          {filterBar.showResetButton && (
            <Button size="sm" variant="ghost" className="h-8 text-xs" style={buttonStyle} title={t('params.resetTitle')} onClick={() => void handleReset()}>
              <RotateCcw className="mr-1 h-3.5 w-3.5" />{filterBar.resetLabel || t('common:action.reset')}
            </Button>
          )}
        </span>
      </div>
      </>
    );
  }

  return (
    <>
    {noticeEl}
    <div data-testid="dashboard-param-bar" style={barStyle}
      data-selected={preview?.selected || undefined} onClick={onBarClick}
      className={`flex ${wrapClass} items-center border-b bg-muted/20 ${selectedClass} ${clickableClass}`}>
      {hasExplicitSubtitle && filterBar.subtitle && (
        <span className="mr-1 whitespace-nowrap font-medium text-foreground" style={subtitleStyle}>{filterBar.subtitle}</span>
      )}
      {barRows.map(({ param, via }) => {
        const value = valueOf(param, via);
        return <label key={`${via}:${param.name}`} className="flex items-center gap-2 text-xs">
          <span className="whitespace-nowrap text-muted-foreground" style={labelStyle}>{param.label || param.name}</span>
          <ParamField param={param} value={value} fieldStyle={fieldStyle}
            onChange={v => (preview ? previewChange(param.name, v) : (via === 'param' ? setParamValue : setPageParamValue)(param.name, v))} />
        </label>;
      })}
      {/* 这一带的值不会自动触发取数（与画布控件同口径），所以必须给出可见的生效入口（除非面板显式关掉） */}
      <span className={`${filterBar.align === 'between' ? 'ml-auto ' : ''}flex items-center gap-2`}>
        {preview && <span data-testid="filter-bar-preview-tag" title="编辑预览：演示筛选栏布局与交互，保存后到查看页/嵌入页按参数取数" className="text-[10px] text-muted-foreground">预览（不取数）</span>}
        {filterBar.showQueryButton && (
          <Button size="sm" variant="outline" className="h-8 text-xs" style={buttonStyle} onClick={() => void (preview ? setUpdatedAt(Date.now()) : refreshCharts(dashboard.id))}>
            <Search className="mr-1 h-3.5 w-3.5" />{filterBar.queryLabel || t('common:action.search')}
          </Button>
        )}
        {filterBar.showResetButton && (
          <Button size="sm" variant="ghost" className="h-8 text-xs" style={buttonStyle} title={t('params.resetTitle')}
            onClick={() => void (preview ? preview.onChange({}) : resetParams(dashboard.id))}>
            <RotateCcw className="mr-1 h-3.5 w-3.5" />{filterBar.resetLabel || t('common:action.reset')}
          </Button>
        )}
      </span>
    </div>
    </>
  );
}
