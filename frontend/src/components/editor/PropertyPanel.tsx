import { useState, useEffect } from 'react';
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '@/components/ui/dialog';
import { DEFAULT_PAGE_GAP, PAGE_COLUMNS, PAGE_GAP_MAX, PAGE_GAP_MIN, PAGE_LABELS, PAGE_ROW, pageColumnPx, pageGap, pageMinHeight, pagePixelRect, pageRows, type PageBreakpoint, type PageGaps } from '@/lib/dashboardPageLayout';
import { minReadableWidth, naturalSizeOf, kpiConfigOf, type Rect } from '@/lib/dashboardDesign';
import { TEMPLATE_DEMO_KEY } from '@/lib/dashboardDemo';
import { t } from '@/i18n/runtime';
import {
  Settings, BarChart3, Move, Paintbrush, Monitor, Grid3x3, Palette, PanelRightClose, SlidersHorizontal,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
import { Separator } from '@/components/ui/separator';
import { ScrollArea } from '@/components/ui/scroll-area';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Slider } from '@/components/ui/slider';
import { Switch } from '@/components/ui/switch';
import { CHART_TYPES, ChartIcon } from '../DashboardChart';
import { configTextEn, enValue, mergeI18n, zhValue } from '@/lib/i18nValue';
import DecisionWidgetConfig from '../decision/DecisionWidgetConfig';
import BoardMotionSection from './BoardMotionSection';
import FilterBarSettings from './FilterBarSettings';
import ChartDataConfigBody from './ChartDataSections';
import { ParamNameSelect, WidgetOptionsEditor } from './ParamSelect';
import { CUSTOM_PRESET, DEFAULT_TIME_PRESET_KEYS, TIME_PRESETS, needsTime, presetLabel } from '@/lib/timePresets';
import type { DashboardParam, PageParam } from '@/stores/dashboardStore';
import { DEFAULT_CHART_SIZE, CANVAS_WIDTH, CANVAS_HEIGHT } from '../../hooks/useCanvasInteraction';

type ElementType = 'chart' | 'control' | 'canvas' | 'filterBar';
const PROPERTY_TABS: [string, string][] = [['appearance', '外观'], ['data', '数据'], ['position', '位置']];

interface Props {
  isOpen: boolean;
  onClose: () => void;
  selectedChart: any;
  pageBreakpoint?: PageBreakpoint;
  pageRect?: Rect;
  onResetPage?: () => void;
  /** 页面网格间距（看板级，按断点）：1 行 = PAGE_ROW px，间距只作用于列之间与自动避让留白 */
  pageGaps?: PageGaps;
  onPageGapChange?: (gap: number) => void;
  selectedElementType: ElementType;
  canvasSize: { width: number; height: number };
  setCanvasSize: (s: { width: number; height: number }) => void;
  canvasBgColor: string;
  setCanvasBgColor: (c: string) => void;
  gridSize: number;
  setGridSize: (g: number) => void;
  scale: number;
  setScale: (s: number) => void;
  allCharts: any[];
  isNewChart: (id: number) => boolean;
  onPropertyChange: (chartId: number, field: string, value: any) => void;
  onPositionChange: (chartId: number, axis: 'x' | 'y' | 'w' | 'h', value: number) => void;
  onWidgetConfigChange: (chartId: number, key: string | Record<string, any>, value?: any) => void;
  /** 双语：写 chart.i18n.config['en-US'][key]（覆盖层，供 widget_label / 控件 label 等英文输入位使用） */
  onWidgetI18nChange?: (chartId: number, key: string, enValue: string) => void;
  /** 双语：写 chart.i18n.name['en-US']（画布卡片标题渲染 chart.name） */
  onNameI18nChange?: (chartId: number, enValue: string) => void;
  onDelete: (chart: any) => void;
  /** 切换图表绑定的数据集（原子更新 source_type/source_id 并清空旧缓存）；不传时回退单字段写 source_id */
  onSourceChange?: (chartId: number, datasetId: number) => void;
  tab: string;
  onTab: (tab: string) => void;
  /** 看板页面参数清单：控件参数名从这儿选，不手填 */
  pageParams?: PageParam[];
  onCreatePageParam?: (param: PageParam) => void;
  /** 控件样式的字模/主题包基线（不含本图覆盖），供面板显示“生效值 + 来源” */
  widgetStyleBase?: Record<string, any>;
  /** 当前挂载的控件字模名（无则按主题包基线说明） */
  widgetVisName?: string;
  /** 看板级 filters 草稿 + 写回（只给「动效」分组用：挂/摘板级字模与板级差量） */
  filters?: any;
  onFiltersChange?: (filters: any) => void;
  /** 「重新播放」：让主画布也临时播一次入场（不只预览色块） */
  onReplayMotion?: () => void;
  /** 顶部筛选栏选中态专用：参数清单、参数改名写回与参数管理弹窗入口 */
  dashboardParams?: DashboardParam[];
  onDashboardParamsChange?: (next: { params: DashboardParam[]; page_params: PageParam[] }) => void;
  onOpenParamsManager?: () => void;
  /** 画布/页面属性分支顶部的「顶部筛选栏设置」快捷入口 */
  onSelectFilterBar?: () => void;
}

export default function PropertyPanel({
  isOpen, onClose, selectedChart, selectedElementType,
  canvasSize, setCanvasSize, canvasBgColor, setCanvasBgColor,
  gridSize, setGridSize, scale, setScale, allCharts,
  isNewChart, onPropertyChange, onPositionChange, onWidgetConfigChange, onWidgetI18nChange, onNameI18nChange,
  onDelete, onSourceChange, pageBreakpoint, pageRect, pageGaps, onPageGapChange, onResetPage, tab, onTab, pageParams, onCreatePageParam,
  widgetStyleBase, widgetVisName, filters, onFiltersChange, onReplayMotion,
  dashboardParams, onDashboardParamsChange, onOpenParamsManager, onSelectFilterBar,
}: Props) {
  const [narrow, setNarrow] = useState(() => window.innerWidth < 1024);
  useEffect(() => {
    const media = window.matchMedia('(max-width: 1023px)');
    const change = () => setNarrow(media.matches);
    change(); media.addEventListener('change', change);
    return () => media.removeEventListener('change', change);
  }, []);
  // 无鼠标用户可用←/→ 在 tab 间移动（WAI-ARIA tablist 惯例）
  const moveTab = (e: React.KeyboardEvent) => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft' && e.key !== 'Home' && e.key !== 'End') return;
    e.preventDefault();
    const current = PROPERTY_TABS.findIndex(([key]) => key === tab);
    const next = e.key === 'ArrowRight' ? (current + 1) % PROPERTY_TABS.length
      : e.key === 'ArrowLeft' ? (current - 1 + PROPERTY_TABS.length) % PROPERTY_TABS.length
      : e.key === 'Home' ? 0 : PROPERTY_TABS.length - 1;
    onTab(PROPERTY_TABS[next][0]);
    document.getElementById(`property-tab-${PROPERTY_TABS[next][0]}`)?.focus();
  };
  const content = (
    <div className="flex h-full min-h-0 flex-col overflow-hidden bg-background">
      <div className="flex items-center justify-between p-3 border-b">
        <h3 className="font-semibold text-sm flex items-center gap-2">
          {selectedElementType === 'filterBar' ? (
            <><SlidersHorizontal className="h-4 w-4" />顶部筛选栏</>
          ) : selectedElementType === 'canvas' ? (
            <><Monitor className="h-4 w-4" />{pageBreakpoint ? '页面属性' : '画布属性'}</>
          ) : selectedElementType === 'control' ? (
            <><Settings className="h-4 w-4" />{t("k_75633debeb")}</>
          ) : (
            <><BarChart3 className="h-4 w-4" />{t("k_766af83e7b")}</>
          )}
        </h3>
        <Button variant="ghost" size="sm" aria-label={t("k_b45526a64d")} className="h-7 w-7 p-0" onClick={onClose}>
          <PanelRightClose className="h-4 w-4" />
        </Button>
      </div>

      {selectedElementType !== 'filterBar' && (
        <div className="flex border-b p-1" role="tablist" aria-label={t("k_b7a98781fb")} onKeyDown={moveTab}>
          {PROPERTY_TABS.map(([key, label]) =>
            <Button key={key} id={`property-tab-${key}`} role="tab" aria-selected={tab === key}
              aria-controls="property-tabpanel" tabIndex={tab === key ? 0 : -1}
              size="sm" variant={tab === key ? 'secondary' : 'ghost'} onClick={() => onTab(key)} className="flex-1">{label}</Button>)}
        </div>
      )}
      <ScrollArea className="flex-1 min-h-0 p-3">
        <div id="property-tabpanel" role="tabpanel" aria-labelledby={selectedElementType === 'filterBar' ? undefined : `property-tab-${tab}`} tabIndex={-1}>
        {selectedElementType === 'filterBar' ? (
          <FilterBarSettings filters={filters || {}} onFiltersChange={onFiltersChange || (() => {})}
            dashboardParams={dashboardParams || []} pageParams={pageParams || []} allCharts={allCharts}
            onParamsChange={onDashboardParamsChange} onOpenParamsManager={onOpenParamsManager} />
        ) : selectedChart && selectedElementType !== 'canvas' ? (
          <div className="space-y-4">
            {/* Type badge */}
            <div className="flex items-center gap-2">
              <Badge variant={selectedElementType === 'control' ? 'secondary' : 'default'}>
                {CHART_TYPES.find(t => t.value === selectedChart.chart_type)?.label || selectedChart.chart_type}
              </Badge>
              {isNewChart(selectedChart.id) && <Badge variant="outline" className="text-xs">{t("k_2cd9e6ce81")}</Badge>}
            </div>

            <Separator />

            {/* Basic info */}
            <div className="space-y-3">
              <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">{t("k_b122f813d5")}</div>
              <div className="space-y-2">
                <Label className="text-xs">{t("k_1be7ae4fc2")}</Label>
                <Input className="h-7 text-xs"
                  value={zhValue(selectedChart, 'name')}
                  onChange={e => onPropertyChange(selectedChart.id, 'name', e.target.value)} />
              </div>
              <div className="space-y-2">
                <Label className="text-xs">英文名称 / Name (EN)</Label>
                <Input className="h-7 text-xs"
                  placeholder="Card title on English UI (optional)"
                  aria-label="英文名称"
                  data-testid="chart-name-en"
                  value={enValue(selectedChart, 'name')}
                  onChange={e => {
                    if (onNameI18nChange) onNameI18nChange(selectedChart.id, e.target.value);
                    else onPropertyChange(selectedChart.id, 'i18n', mergeI18n(selectedChart.i18n, 'name', e.target.value));
                  }} />
                <p className="text-[10px] text-muted-foreground">英文界面卡片标题取此处；留空回落中文名称。</p>
              </div>
              <div className="space-y-2">
                <Label className="text-xs">{t("k_e4e46c7235")}</Label>
                {/* 图表卡与控件卡各自只能在同类内换型：跨类改型会留下不匹配的 source_type 与数据配置 */}
                <Select value={selectedChart.chart_type}
                  onValueChange={v => onPropertyChange(selectedChart.id, 'chart_type', v)}>
                  <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {CHART_TYPES.filter(ct => ct.value.startsWith('widget_') === selectedChart.chart_type?.startsWith('widget_')).map(ct => (
                      <SelectItem key={ct.value} value={ct.value} className="text-xs">
                        <span className="flex items-center gap-2">
                          <ChartIcon name={ct.icon} className="h-3 w-3" />
                          {ct.label}
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {selectedChart.chart_type?.startsWith('widget_') && (
                  <p className="text-[10px] text-muted-foreground">{t("k_a25105dccc")}</p>
                )}
              </div>
            </div>

            <Separator />

            {/* Position & Size：与其他 tab 一致按条件渲染，不再用 hidden 常驻 DOM */}
            {tab === 'position' && <><div className="space-y-3">
              <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider flex items-center gap-1">
                <Move className="h-3 w-3" /> {pageBreakpoint ? `${PAGE_LABELS[pageBreakpoint]}网格位置与大小` : '位置与大小'}
              </div>
              <div className="grid grid-cols-2 gap-2">
                {(['x', 'y', 'w', 'h'] as const).map(axis => (
                  <div key={axis} className="space-y-1">
                    <Label className="text-[10px] text-muted-foreground">{pageBreakpoint ? { x: '起始列（从 0 开始）', y: '起始行（从 0 开始）', w: '跨列数', h: '跨行数' }[axis] : axis === 'x' ? 'X' : axis === 'y' ? 'Y' : axis === 'w' ? '宽度' : '高度'}</Label>
                    <Input type="number" aria-label={`${pageBreakpoint ? '页面' : '大屏'}布局 ${axis}`} className="h-7 text-xs"
                      min={axis === 'w' || axis === 'h' ? 1 : 0}
                      value={(pageBreakpoint ? pageRect?.[axis] : selectedChart.position?.[axis]) ?? (axis === 'w' ? DEFAULT_CHART_SIZE.w : axis === 'h' ? DEFAULT_CHART_SIZE.h : 0)}
                      onChange={e => onPositionChange(selectedChart.id, axis, Number(e.target.value) || 0)} />
                  </div>
                ))}
              </div>
              {/* 不设下限：大小由人主动控制；提示只交代网格量子，不静默夹值 */}
              {pageBreakpoint && pageRect && <p className="text-[10px] text-muted-foreground font-mono">
                ≈ {Math.round(pagePixelRect(pageRect, pageBreakpoint, pageGaps).w)} × {Math.round(pagePixelRect(pageRect, pageBreakpoint, pageGaps).h)} px
                （1 列 ≈ {Math.round(pageColumnPx(pageBreakpoint, pageGaps))}px · 1 行 = {PAGE_ROW}px）
              </p>}
              <p className="text-[10px] text-muted-foreground">
                {pageBreakpoint
                  ? `不限制最小值（宽度步进 1 列 ≈ ${Math.round(pageColumnPx(pageBreakpoint, pageGaps))}px，高度步进 1 行 = ${PAGE_ROW}px）；本类型建议 ${pageRows(pageMinHeight(selectedChart.chart_type))} 行起步，可自由缩小。`
                  : `不限制最小值，大小由你控制；本类型建议 ${naturalSizeOf(selectedChart.chart_type).w}×${naturalSizeOf(selectedChart.chart_type).h}px 起步。`}
              </p>
              {(() => {
                /* 日期类控件的原生输入框有内在最小宽，压不下去也换不了行（卡片高度只有一行），
                   宽度不够时用户看到的就是“只有开始日期”——这里显式报出来并给一键补宽，不静默裁切。 */
                const min = minReadableWidth(selectedChart.chart_type);
                if (!min) return null;
                const inPage = !!(pageBreakpoint && pageRect);
                const pxW = inPage ? pagePixelRect(pageRect!, pageBreakpoint!, pageGaps).w : (selectedChart.position?.w ?? 0);
                if (!pxW || pxW >= min) return null;
                const span = inPage ? Math.ceil((min + pageGap(pageBreakpoint!, pageGaps)) / pageColumnPx(pageBreakpoint!, pageGaps)) : min;
                return <div role="alert" className="rounded-md border border-amber-300 bg-amber-50/60 px-2 py-1.5 text-[11px] text-amber-900 dark:text-amber-200">
                  <div className="mb-1">当前宽 ≈{Math.round(pxW)}px，本控件需要 ≥{min}px；宽度不够时结束日期会被裁掉（只展示一半）。</div>
                  <Button size="sm" variant="outline" className="h-6 text-[11px]"
                    onClick={() => onPositionChange(selectedChart.id, 'w', span)}>
                    {inPage ? `补宽到 ${span} 列` : `补宽到 ${min}px`}
                  </Button>
                </div>;
              })()}
            </div><Separator /></>}

            {/* Widget config */}
            {tab === 'data' && selectedChart.chart_type?.startsWith('widget_') && (
              <WidgetConfig
                chart={selectedChart}
                allCharts={allCharts}
                pageParams={pageParams || []}
                onCreatePageParam={onCreatePageParam}
                onWidgetConfigChange={onWidgetConfigChange} onWidgetI18nChange={onWidgetI18nChange}
              />
            )}

            <Separator />

            {/* Style settings */}
            {tab === 'appearance' && (selectedChart.chart_type?.startsWith('widget_') ? <StyleSettings
              chart={selectedChart} onWidgetConfigChange={onWidgetConfigChange} base={widgetStyleBase} visName={widgetVisName}
            /> : <ChartCardAppearance
              chart={selectedChart} onWidgetConfigChange={onWidgetConfigChange}
            />)}

            {/* 非控件图表数据配置：唯一入口收在侧边栏「数据」页（高级配置弹窗已退休） */}
            {tab === 'data' && !selectedChart.chart_type?.startsWith('widget_') && <div className="space-y-3 text-xs">
              {selectedChart.config?.[TEMPLATE_DEMO_KEY] === true && <p role="note" className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1.5 text-amber-700">
                图表样式示例数据（模板内置）：当前展示的是预设演示数值。绑定真实数据集并保存后自动替换示例数据。
              </p>}
              <ChartDataConfigBody
                chart={selectedChart}
                onSourceChange={onSourceChange || ((id, dsId) => {
                  onPropertyChange(id, 'source_type', dsId ? 'dataset' : 'empty');
                  onPropertyChange(id, 'source_id', dsId || null);
                })}
                onWidgetConfigChange={onWidgetConfigChange}
                onWidgetI18nChange={onWidgetI18nChange}
              />
            </div>}

            <div className="h-2" />
          </div>
        ) : pageBreakpoint ? <div className="space-y-3 text-sm">
          {onSelectFilterBar && (
            <Button type="button" variant="outline" size="sm" className="h-7 w-full justify-start text-xs" onClick={onSelectFilterBar}>
              <SlidersHorizontal className="mr-1.5 h-3.5 w-3.5" />顶部筛选栏设置
            </Button>
          )}
          <p>{PAGE_LABELS[pageBreakpoint]} · {PAGE_COLUMNS[pageBreakpoint]} 列 · 列宽 ≈ {Math.round(pageColumnPx(pageBreakpoint, pageGaps))}px</p>
          {/* 间距从“只读文本”变成真控件：滑杆粗调 + 数字框精调（0–64px，1px 一档） */}
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <Label className="text-xs">{t("k_c883132fce")}</Label>
              <span className="font-mono text-[10px] text-muted-foreground">{pageGap(pageBreakpoint, pageGaps)}px</span>
            </div>
            <Slider aria-label={`${PAGE_LABELS[pageBreakpoint]}图表间距滑杆`} min={PAGE_GAP_MIN} max={32} step={2}
              value={[pageGap(pageBreakpoint, pageGaps)]} onValueChange={([v]) => onPageGapChange?.(v)} />
            <div className="flex items-center gap-2">
              <Input type="number" className="h-7 w-20 text-xs" min={PAGE_GAP_MIN} max={PAGE_GAP_MAX} step={1}
                aria-label={`${PAGE_LABELS[pageBreakpoint]}图表间距（像素）`} value={pageGap(pageBreakpoint, pageGaps)}
                onChange={e => { const value = Number(e.target.value); if (Number.isFinite(value)) onPageGapChange?.(value); }} />
              <span className="text-[10px] text-muted-foreground">0–{PAGE_GAP_MAX}px 精调（默认 {DEFAULT_PAGE_GAP[pageBreakpoint]}）</span>
            </div>
          </div>
          <p className="text-xs text-muted-foreground">1 行 = {PAGE_ROW}px（高度步进）、1 列 ≈ {Math.round(pageColumnPx(pageBreakpoint, pageGaps))}px（宽度步进）；间距只作用于列之间与自动避让留白，不再把卡片高度拉扇。仅修改当前断点，未调整的平板和手机布局从桌面派生。</p>
          <Button variant="outline" size="sm" onClick={onResetPage}>{t("k_b0b837db00")}</Button>
          {/* 板级动效：只在外观页出现（与阅读/播放面的「出现效果」同一份解析） */}
          {tab === 'appearance' && onFiltersChange && <BoardMotionSection filters={filters || {}} onFiltersChange={onFiltersChange} onReplay={onReplayMotion} />}
        </div> : (
          /* Canvas Properties */
          <>
          {onSelectFilterBar && (
            <div className="mb-4">
              <Button type="button" variant="outline" size="sm" className="h-7 w-full justify-start text-xs" onClick={onSelectFilterBar}>
                <SlidersHorizontal className="mr-1.5 h-3.5 w-3.5" />顶部筛选栏设置
              </Button>
            </div>
          )}
          <CanvasProperties
            canvasSize={canvasSize}
            setCanvasSize={setCanvasSize}
            canvasBgColor={canvasBgColor}
            setCanvasBgColor={setCanvasBgColor}
            gridSize={gridSize}
            setGridSize={setGridSize}
            scale={scale}
            setScale={setScale}
            allCharts={allCharts}
          />
          {/* CanvasProperties 自带 space-y，这里只补层间距（否则两个分组粘成一块） */}
          {tab === 'appearance' && onFiltersChange && <div className="mt-4"><BoardMotionSection filters={filters || {}} onFiltersChange={onFiltersChange} onReplay={onReplayMotion} /></div>}
          </>
        )}
        </div>
      </ScrollArea>

      {/* Fixed footer */}
      {selectedChart && selectedElementType !== 'canvas' && selectedElementType !== 'filterBar' && (
        <div className="flex-shrink-0 border-t p-3 space-y-2 bg-background">
          <Button className="w-full" size="sm" variant="destructive" onClick={() => onDelete(selectedChart)}>
            <Settings className="h-4 w-4 mr-2" />
            删除{selectedElementType === 'control' ? '控件' : '图表'}
          </Button>
        </div>
      )}
    </div>
  );
  if (narrow) return <Dialog open={isOpen} onOpenChange={open => { if (!open) onClose(); }}><DialogContent className="left-auto right-0 top-0 h-[100dvh] max-h-[100dvh] w-[min(320px,95vw)] translate-x-0 translate-y-0 rounded-none p-0 flex flex-col gap-0">
    <DialogTitle className="sr-only">{t("k_82eb970022")}</DialogTitle><DialogDescription className="sr-only">{t("k_ec85716201")}</DialogDescription>{content}
  </DialogContent></Dialog>;
  return <aside className={`shrink-0 overflow-hidden border-l ${isOpen ? 'w-[300px]' : 'hidden'}`}>{content}</aside>;
}

// ========== Sub-components ==========

function WidgetConfig({ chart, allCharts, pageParams, onCreatePageParam, onWidgetConfigChange, onWidgetI18nChange }: {
  chart: any; allCharts: any[]; pageParams: PageParam[]; onCreatePageParam?: (param: PageParam) => void;
  onWidgetConfigChange: (id: number, key: string, value: any) => void;
  onWidgetI18nChange?: (id: number, key: string, enValue: string) => void;
}) {
  const type: string = chart.chart_type;
  const isButton = ['widget_search', 'widget_reset', 'widget_export'].includes(type);
  const isLabel = type === 'widget_label';
  // 决策建议卡：不写参数（只读参数）、也没有标签/占位可配，写了无消费方 = 假旋钮
  const isDecision = type === 'widget_decision';
  const takesParam = !isButton && !isLabel && !isDecision;
  const targetChartId = typeof chart.config?.targetChartId === 'number' ? chart.config.targetChartId : 0;
  // 选项显示图表 name（ui-resource-display）；value 用 id 是实现细节
  const exportTargets = (allCharts || []).filter(c => !String(c.chart_type || '').startsWith('widget_'));
  return (
    <div className="space-y-3">
      <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">{t("k_8786320c1f")}</div>

      {isDecision && (
        <DecisionWidgetConfig chart={chart} pageParams={pageParams}
          onWidgetConfigChange={onWidgetConfigChange} />
      )}

      {chart.chart_type === 'widget_label' && (
        <div className="space-y-2">
          <Label className="text-xs">{t("k_102d692a3b")}</Label>
          <textarea
            className="w-full text-xs rounded-md border border-input bg-background px-2 py-1.5 min-h-[60px] resize-y"
            value={chart.config_zh?.content ?? chart.config?.content ?? ''}
            onChange={e => onWidgetConfigChange(chart.id, 'content', e.target.value)}
            placeholder={t("k_eabd27384f")}
          />
          {/* 双语：说明卡的 English 输入位；留空 = 英文界面回落中文（后端 localize_display 记 fallback） */}
          <Label className="text-xs text-muted-foreground">{t('k_5dc39da8cf')}</Label>
          <textarea
            className="w-full text-xs rounded-md border border-input bg-background px-2 py-1.5 min-h-[60px] resize-y"
            value={configTextEn(chart, 'content')}
            onChange={e => onWidgetI18nChange?.(chart.id, 'content', e.target.value)}
            placeholder="Note body shown on the English UI (optional)"
            aria-label={t('k_5dc39da8cf')}
            data-testid="note-content-en"
          />
        </div>
      )}

      {takesParam && (
        <ParamNameSelect label={t("k_33656c610f")} value={chart.config?.paramKey || ''} params={pageParams}
          placeholder="如 site / date_start"
          onChange={v => {
            onWidgetConfigChange(chart.id, 'paramKey', v);
            // 选了参数就把业务名带进标签（没手填过标签时），否则画布上只能看到内部键名
            const hit = pageParams.find(p => p.name === v);
            if (hit && !(chart.config?.label || '').trim()) onWidgetConfigChange(chart.id, 'label', hit.label || hit.name);
          }}
          onCreate={p => onCreatePageParam?.(p)} />
      )}

      {!isDecision && (
      <div className="space-y-2">
        <Label className="text-xs">
          {isButton ? '按钮文字' : isLabel ? '名称' : '标签文字'}
        </Label>
        <Input className="h-7 text-xs"
          value={chart.config_zh?.label ?? chart.config?.label ?? ''}
          onChange={e => onWidgetConfigChange(chart.id, 'label', e.target.value)} />
        <Label className="text-xs text-muted-foreground">英文标签 / Label (EN)</Label>
        <Input className="h-7 text-xs"
          placeholder="English label (optional)"
          aria-label="英文标签"
          data-testid="widget-label-en"
          value={configTextEn(chart, 'label')}
          onChange={e => onWidgetI18nChange?.(chart.id, 'label', e.target.value)} />
      </div>
      )}

      {takesParam && (
        <>
          <div className="grid grid-cols-2 items-center gap-2">
            <div className="space-y-1">
              <Label className="text-xs">{t("k_6c64d7e6ab")}</Label>
              <Switch checked={chart.config?.showLabel !== false}
                onCheckedChange={v => onWidgetConfigChange(chart.id, 'showLabel', v)} />
            </div>
            <div className="space-y-1">
              <Label className="text-xs">{t("k_fd6782ee52")}</Label>
              <Select value={chart.config?.labelPosition || 'left'} onValueChange={v => onWidgetConfigChange(chart.id, 'labelPosition', v)}>
                <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="left" className="text-xs">{t("k_440495fc2d")}</SelectItem>
                  <SelectItem value="top" className="text-xs">{t("k_c847d66f6b")}</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="space-y-2">
            <Label className="text-xs">{t("k_fe838cb782")}</Label>
            <Input className="h-7 text-xs"
              value={chart.config_zh?.placeholder ?? chart.config?.placeholder ?? ''}
              onChange={e => onWidgetConfigChange(chart.id, 'placeholder', e.target.value)} />
            <Label className="text-xs text-muted-foreground">英文占位提示 / Placeholder (EN)</Label>
            <Input className="h-7 text-xs"
              placeholder="English placeholder (optional)"
              aria-label="英文占位提示"
              data-testid="widget-placeholder-en"
              value={configTextEn(chart, 'placeholder')}
              onChange={e => onWidgetI18nChange?.(chart.id, 'placeholder', e.target.value)} />
          </div>
          {/* 日期范围的默认值由下方「默认选项」控制（不预设 = 默认空值，由用户自己选），
              这里的 defaultValue 对 daterange 无消费方，渲染出来就是“存了不生效”的假旋钮 */}
          {type !== 'widget_daterange' && (
            <div className="space-y-2">
              <Label className="text-xs">{t("k_d93919c37b")}</Label>
              <Input className="h-7 text-xs"
                value={chart.config?.defaultValue || ''}
                onChange={e => onWidgetConfigChange(chart.id, 'defaultValue', e.target.value)} />
            </div>
          )}
          {type === 'widget_daterange' ? (
            <div className="grid grid-cols-2 gap-2">
              {(['start', 'end'] as const).map((slot, i) => {
                const parts = String(chart.config?.bind_param || '').split(',').map(s => s.trim());
                return <ParamNameSelect key={slot} label={slot === 'start' ? '绑定开始参数' : '绑定结束参数'}
                  value={parts[i] || ''} params={pageParams} onChange={v => {
                    const next = [...parts]; next[i] = v;
                    onWidgetConfigChange(chart.id, 'bind_param', next.filter(Boolean).join(','));
                  }} onCreate={p => onCreatePageParam?.(p)} />
              })}
            </div>
          ) : (
            <ParamNameSelect label={t("k_8a2be008ce")} value={chart.config?.bind_param || ''} params={pageParams}
              placeholder={t("k_9a0ee40403")} onChange={v => onWidgetConfigChange(chart.id, 'bind_param', v)}
              onCreate={p => onCreatePageParam?.(p)} />
          )}
        </>
      )}

      {type === 'widget_daterange' && <>
        <div className="grid grid-cols-2 gap-2">
          <div className="space-y-1">
            <Label className="text-xs">{t("k_924f63b2f6")}</Label>
            <Select value={chart.config?.granularity || 'date'} onValueChange={v => onWidgetConfigChange(chart.id, 'granularity', v)}>
              <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="date" className="text-xs">{t("k_b76451d2ac")}</SelectItem>
                <SelectItem value="datetime" className="text-xs">{t("k_8210452c24")}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <Label className="text-xs">{t("k_31bb6f06c8")}</Label>
            <Select value={chart.config?.defaultPreset || CUSTOM_PRESET} onValueChange={v => onWidgetConfigChange(chart.id, 'defaultPreset', v === CUSTOM_PRESET ? undefined : v)}>
              <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                {TIME_PRESETS.map(p => <SelectItem key={p.key} value={p.key} className="text-xs">{presetLabel(p)}</SelectItem>)}
                <SelectItem value={CUSTOM_PRESET} className="text-xs">{t("k_3dc275b357")}</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </div>
        <div className="space-y-1">
          <Label className="text-xs">{t("k_a7a74e23ed")}</Label>
          <div className="flex flex-wrap gap-x-3 gap-y-1">
            {TIME_PRESETS.map(p => {
              const checked = !Array.isArray(chart.config?.presets) || chart.config.presets.includes(p.key);
              return <label key={p.key} className="flex items-center gap-1 text-[11px]">
                <input type="checkbox" checked={checked} onChange={e => {
                  const base: string[] = Array.isArray(chart.config?.presets) ? chart.config.presets : DEFAULT_TIME_PRESET_KEYS;
                  const next = e.target.checked ? [...base, p.key] : base.filter((k: string) => k !== p.key);
                  onWidgetConfigChange(chart.id, 'presets', DEFAULT_TIME_PRESET_KEYS.filter(k => next.includes(k)));
                }} />
                {presetLabel(p)}
              </label>;
            })}
          </div>
          {Array.isArray(chart.config?.presets) && chart.config.presets.length === 0 && (
            <p className="text-[10px] text-muted-foreground">{t("k_6eef6a1f3d")}</p>
          )}
        </div>
        <div className="space-y-2">
          <Label className="text-xs">{t("k_1ea259174d")}</Label>
          <Input type="number" className="h-7 text-xs" min={1}
            value={chart.config?.rangeMaxDays ?? 365}
            onChange={e => onWidgetConfigChange(chart.id, 'rangeMaxDays', e.target.value ? Number(e.target.value) : undefined)} />
          <p className="text-[10px] text-muted-foreground">{t("k_a01c057f88")}</p>
        </div>
        {(chart.config?.granularity === 'datetime' || needsTime(chart.config?.defaultPreset)) && (
          <p className="text-[10px] text-muted-foreground">
            当前会下发带时分秒的区间，请确认图表 SQL 比较的列是时间戳；若列是 DATE，小时级窗口会退化成整天。
          </p>
        )}
      </>}

      {type === 'widget_export' && (
        <div className="space-y-2">
          <Label className="text-xs">{t("k_a0a45d39e2")}</Label>
          <Select value={targetChartId ? String(targetChartId) : ''} onValueChange={v => onWidgetConfigChange(chart.id, 'targetChartId', Number(v))}>
            <SelectTrigger className="h-7 text-xs"><SelectValue placeholder={t("k_5d93cf7350")} /></SelectTrigger>
            <SelectContent>
              {exportTargets.map(c => <SelectItem key={c.id} value={String(c.id)} className="text-xs">{c.name}</SelectItem>)}
            </SelectContent>
          </Select>
          {!targetChartId && (
            <p role="alert" className="text-[10px] text-destructive">{t("k_7cf2bb77f7")}</p>
          )}
          {!!targetChartId && !exportTargets.some(c => c.id === targetChartId) && (
            <p role="alert" className="text-[10px] text-destructive">{t("k_d8b6336d2c")}</p>
          )}
          {!!targetChartId && exportTargets.some(c => c.id === targetChartId) && (
            <p className="text-[10px] text-muted-foreground">{t("k_49744814f5")}</p>
          )}
        </div>
      )}

      {(type === 'widget_select' || type === 'widget_multi_select') && (
        <WidgetOptionsEditor
          value={(chart.config?.options || []) as { label: string; value: string }[]}
          onChange={opts => onWidgetConfigChange(chart.id, 'options', opts)} />
      )}

      {chart.chart_type === 'widget_number' && (
        <div className="grid grid-cols-3 gap-2">
          {['min', 'max', 'step'].map(field => (
            <div key={field} className="space-y-1">
              <Label className="text-[10px] text-muted-foreground">{field === 'min' ? '最小值' : field === 'max' ? '最大值' : '步长'}</Label>
              <Input type="number" className="h-7 text-xs"
                value={chart.config?.[field] ?? (field === 'step' ? 1 : '')}
                onChange={e => onWidgetConfigChange(chart.id, field, e.target.value ? Number(e.target.value) : undefined)} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// 单图背景预设（只写本图 config 覆盖，渲染仍走 resolveChartDesign/useChartDesign 管线）：
// 浅纯色只改 cardBg；深色系/渐变主卡成套写入白字搭配（按钮文案明示「白字」），避免深底深字看不清。
const CARD_BG_SOLID_PRESETS = [
  { label: '纯白', value: '#ffffff' }, { label: '浅灰', value: '#f8fafc' },
  { label: '淡蓝', value: '#eff6ff' }, { label: '淡青', value: '#ecfeff' },
  { label: '淡绿', value: '#ecfdf5' }, { label: '淡琥珀', value: '#fffbeb' },
  { label: '淡紫', value: '#f5f3ff' }, { label: '暖粉', value: '#fdf2f8' },
];
const CARD_CHART_COLORS = [
  '#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de', '#3ba272', '#fc8452',
  '#9a60b4', '#ea7ccc', '#48b8d0', '#f7c5a0', '#d4a4eb', '#a3d4f7', '#b8e6b8',
];
const AXISLESS_CHART_TYPES = new Set([
  'table_value', 'big_number', 'big_number_trend', 'text_display', 'donut', 'progress_rank',
  'china_map', 'world_map', 'kpi_card', 'gauge',
]);
const CARD_BG_DARK_PRESETS = [
  { label: '深海蓝白字', cardBg: 'linear-gradient(135deg, #2563eb 0%, #1e3a8a 100%)', titleColor: '#ffffff', valueColor: '#ffffff', labelColor: '#dbeafe' },
  { label: '晴空蓝白字', cardBg: 'linear-gradient(135deg, #3b82f6 0%, #1d4ed8 100%)', titleColor: '#ffffff', valueColor: '#ffffff', labelColor: '#dbeafe' },
  { label: '墨玉绿白字', cardBg: 'linear-gradient(135deg, #10b981 0%, #065f46 100%)', titleColor: '#ffffff', valueColor: '#ffffff', labelColor: '#d1fae5' },
  { label: '曜石黑底白字', cardBg: '#111827', titleColor: '#ffffff', valueColor: '#ffffff', labelColor: '#d1d5db' },
  { label: '深紫白字', cardBg: 'linear-gradient(135deg, #6366f1 0%, #3730a3 100%)', titleColor: '#ffffff', valueColor: '#ffffff', labelColor: '#e0e7ff' },
];

function hexColorOf(value: unknown, fallback: string): string {
  if (typeof value !== 'string') return fallback;
  const v = value.trim();
  if (/^#[0-9a-fA-F]{6}$/.test(v)) return v;
  if (/^#[0-9a-fA-F]{3}$/.test(v)) return '#' + v.slice(1).split('').map(ch => ch + ch).join('');
  return fallback;
}

/** 非控件图表的外观设置：单图背景色（取色器/色板/渐变主卡预设/自定义 CSS）+ 文字配色 + 恢复字模默认 */
function ChartCardAppearance({ chart, onWidgetConfigChange }: {
  chart: any; onWidgetConfigChange: (id: number, key: string | Record<string, any>, value?: any) => void;
}) {
  const cfg = chart.config || {};
  const setOne = (key: string, value: unknown) => onWidgetConfigChange(chart.id, key, value);
  const patch = (values: Record<string, string>) => onWidgetConfigChange(chart.id, values);
  const isTrendKpi = chart.chart_type === 'big_number_trend' || chart.chart_type === 'text_display';
  const isKpiCard = isTrendKpi && !!kpiConfigOf(cfg);
  // KPI 卡片 HTML 分支的标签/副行色读 kpiLabelColor/kpiCaptionColor：直接暴露这两个键，避免被主题包同名值遮蔽
  const textFields: Array<[string, string]> = isKpiCard
    ? [['titleColor', '标题颜色'], ['valueColor', '指标颜色'], ['kpiLabelColor', '标签颜色'], ['kpiCaptionColor', '副行颜色']]
    : [['titleColor', '标题颜色'], ['valueColor', '指标颜色'], ['labelColor', '标签颜色']];
  const kpiLabelDefaults: Record<string, string> = isKpiCard ? { kpiLabelColor: '#dbeafe', kpiCaptionColor: '#dbeafe' } : {};
  const kpiWhiteDefaults: Record<string, string> = isKpiCard ? { kpiLabelColor: '#e2e8f0', kpiCaptionColor: '#e2e8f0' } : {};
  const kpiClearDefaults: Record<string, string> = isKpiCard ? { kpiLabelColor: '', kpiCaptionColor: '' } : {};
  return (
    <div className="space-y-4">
      <p className="text-xs text-muted-foreground">{t("k_b4c2d88ecc")}</p>

      <div className="space-y-2">
        <div className="flex items-center justify-between">
          <Label className="text-xs">卡片背景色</Label>
          <Button type="button" variant="link" size="sm" className="h-auto p-0 text-[11px]"
            disabled={!cfg.cardBg} onClick={() => setOne('cardBg', '')}>恢复默认背景</Button>
        </div>
        <div className="flex items-center gap-2">
          {/* 色条预览真实背景（含渐变），避免渐变值被回退成白色色块误导用户 */}
          <div aria-label="卡片背景预览条" className="h-8 w-8 shrink-0 rounded border" style={{ background: cfg.cardBg || '#ffffff' }} />
          <input type="color" aria-label="卡片背景取色器" title="选择纯色背景" className="h-8 w-8 shrink-0 cursor-pointer rounded border"
            value={hexColorOf(cfg.cardBg, '#ffffff')} onChange={e => setOne('cardBg', e.target.value)} />
          <Input aria-label="卡片背景色值" className="h-8 flex-1 font-mono text-xs"
            value={cfg.cardBg || ''} placeholder={t("k_40bb65de1c")}
            onChange={e => setOne('cardBg', e.target.value)} />
        </div>
        <div className="space-y-1.5">
          <p className="text-[11px] text-muted-foreground">纯色背景（只改背景，不动文字色）</p>
          <div className="grid grid-cols-8 gap-1.5">
            {CARD_BG_SOLID_PRESETS.map(p => (
              <button key={p.value} type="button" title={p.label} aria-label={`背景色 ${p.label}`}
                onClick={() => setOne('cardBg', p.value)}
                className={`h-6 rounded border ${cfg.cardBg === p.value ? 'ring-2 ring-primary ring-offset-1' : ''}`}
                style={{ background: p.value }} />
            ))}
          </div>
        </div>
        <div className="space-y-1.5">
          <p className="text-[11px] text-muted-foreground">渐变/深底主卡（自动配白字，其它图表不受影响）</p>
          <div className="grid grid-cols-3 gap-1.5">
            {CARD_BG_DARK_PRESETS.map(p => (
              <button key={p.label} type="button" aria-label={`背景预设 ${p.label}`}
                onClick={() => patch({ cardBg: p.cardBg, titleColor: p.titleColor, valueColor: p.valueColor, labelColor: p.labelColor, ...(isKpiCard ? { kpiLabelColor: p.labelColor, kpiCaptionColor: p.labelColor } : kpiLabelDefaults) })}
                className={`overflow-hidden rounded-md border text-center ${cfg.cardBg === p.cardBg ? 'ring-2 ring-primary ring-offset-1' : ''}`}>
                <span className="block h-7 w-full" style={{ background: p.cardBg }} />
                <span className="block bg-background py-0.5 text-[10px] leading-4 text-foreground">{p.label}</span>
              </button>
            ))}
          </div>
        </div>
      </div>

      {isKpiCard && (
        <div className="space-y-3 border-t pt-3">
          <Label className="text-xs font-medium">文字与数据位置（卡片内）</Label>
          <div className="grid grid-cols-2 gap-2">
            <div className="space-y-1">
              <Label className="text-[11px] font-normal">垂直位置</Label>
              <Select value={cfg.kpiJustify || '__follow__'} onValueChange={v => setOne('kpiJustify', v === '__follow__' ? '' : v)}>
                <SelectTrigger aria-label="KPI垂直位置" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="__follow__">跟随字模默认</SelectItem>
                  <SelectItem value="flex-start">顶部对齐</SelectItem>
                  <SelectItem value="center">垂直居中</SelectItem>
                  <SelectItem value="flex-end">底部对齐</SelectItem>
                  <SelectItem value="space-between">上下分布</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1">
              <Label className="text-[11px] font-normal">水平对齐</Label>
              <Select value={cfg.kpiAlign || 'flex-start'} onValueChange={v => setOne('kpiAlign', v)}>
                <SelectTrigger aria-label="KPI水平对齐" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="flex-start">左对齐</SelectItem>
                  <SelectItem value="center">居中</SelectItem>
                  <SelectItem value="flex-end">右对齐</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="space-y-1">
            <Label className="text-[11px] font-normal">卡片内边距</Label>
            <Input aria-label="KPI卡片内边距" className="h-8 text-xs" placeholder="如 24 或 16px 24px，留空跟随字模"
              value={cfg.cardPadding ?? ''}
              onChange={e => {
                const raw = e.target.value.trim();
                setOne('cardPadding', raw === '' ? '' : (/^\d+$/.test(raw) ? Number(raw) : raw));
              }} />
          </div>
          <div className="flex items-center justify-between gap-2">
            <Label className="text-[11px] font-normal">显示卡片内标签</Label>
            <Switch aria-label="KPI显示标签" checked={cfg.kpiShowLabel === true} onCheckedChange={v => setOne('kpiShowLabel', v)} />
          </div>
          <Separator />
          <Label className="text-xs font-medium">字体大小（卡片内）</Label>
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <Label className="text-[11px] font-normal">主值字号</Label>
              <span className="text-[11px] text-muted-foreground">{Number(cfg.valueFontSize) > 0 ? Number(cfg.valueFontSize) : 32}px</span>
            </div>
            <Slider aria-label="主值字号滑块" min={14} max={96} step={1}
              value={[Number(cfg.valueFontSize) > 0 ? Number(cfg.valueFontSize) : 32]}
              onValueChange={([v]) => setOne('valueFontSize', v)} />
          </div>
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <Label className="text-[11px] font-normal">标签字号</Label>
              <span className="text-[11px] text-muted-foreground">{Number(cfg.kpiLabelFontSize) > 0 ? Number(cfg.kpiLabelFontSize) : 12}px</span>
            </div>
            <Slider aria-label="标签字号滑块" min={10} max={32} step={1}
              value={[Number(cfg.kpiLabelFontSize) > 0 ? Number(cfg.kpiLabelFontSize) : 12]}
              onValueChange={([v]) => setOne('kpiLabelFontSize', v)} />
          </div>
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <Label className="text-[11px] font-normal">副行字号（环比/说明）</Label>
              <span className="text-[11px] text-muted-foreground">{Number(cfg.kpiSubFontSize) > 0 ? Number(cfg.kpiSubFontSize) : 12}px</span>
            </div>
            <Slider aria-label="副行字号滑块" min={10} max={32} step={1}
              value={[Number(cfg.kpiSubFontSize) > 0 ? Number(cfg.kpiSubFontSize) : 12]}
              onValueChange={([v]) => setOne('kpiSubFontSize', v)} />
          </div>
        </div>
      )}

      <div className="space-y-2 border-t pt-3">
        <div className="flex flex-wrap items-center justify-between gap-1">
          <Label className="text-xs">文字配色（本图覆盖）</Label>
          <div className="flex items-center gap-2">
            <Button type="button" variant="outline" size="sm" className="h-6 px-2 text-[11px]"
              onClick={() => patch({ titleColor: '#ffffff', valueColor: '#ffffff', labelColor: '#e2e8f0', ...kpiWhiteDefaults })}>深底一键白字</Button>
            <Button type="button" variant="link" size="sm" className="h-auto p-0 text-[11px]"
              onClick={() => patch({ titleColor: '', valueColor: '', labelColor: '', ...kpiClearDefaults })}>全部沿用字模</Button>
          </div>
        </div>
        {textFields.map(([key, label]) => (
          <div key={key} className="space-y-1">
            <div className="flex items-center justify-between">
              <Label className="text-[11px] font-normal">{label}</Label>
              <button type="button" aria-label={`清除${label}`} disabled={!cfg[key]}
                onClick={() => setOne(key, '')}
                className="text-[10px] text-muted-foreground hover:text-foreground disabled:opacity-40">清除</button>
            </div>
            <div className="flex items-center gap-2">
              <input type="color" aria-label={`${label}取色器`} className="h-7 w-7 shrink-0 cursor-pointer rounded border"
                value={hexColorOf(cfg[key], '#111827')} onChange={e => setOne(key, e.target.value)} />
              <Input aria-label={label} className="h-7 flex-1 font-mono text-xs"
                value={cfg[key] || ''} placeholder={t("k_40bb65de1c")} onChange={e => setOne(key, e.target.value)} />
            </div>
          </div>
        ))}
      </div>

      {isTrendKpi && !isKpiCard && (
        <div className="space-y-2 border-t pt-3 rounded-md bg-muted/40 p-2.5">
          <p className="text-[11px] text-muted-foreground">当前为趋势大数字自动排版；开启 KPI 主副行卡片后，可精确调整文字与数据的位置、字号和副行文案。</p>
          <Button type="button" size="sm" variant="outline" className="h-7 text-xs w-full"
            onClick={() => setOne('kpi', { valueField: cfg.yCol || undefined, deltaLabel: 'vs previous period' })}>
            开启 KPI 主副行卡片以配置位置与字号
          </Button>
        </div>
      )}

      {/* 通用样式：只露出当前图型真实消费的旋钮（KPI 卡不吃色板、表格不吃色板，不再露无用色块） */}
      <div className="space-y-3 border-t pt-3">
        <Label className="text-xs font-medium">图表样式</Label>
        {!isKpiCard && chart.chart_type !== 'table_value' && (
          <div className="space-y-1.5">
            <Label className="text-[11px] font-normal">颜色方案（系列色板）</Label>
            <div className="flex flex-wrap gap-1.5">
              {CARD_CHART_COLORS.map(color => (
                <button key={color} type="button" aria-label={`色板色 ${color}`}
                  onClick={() => {
                    const current: string[] = cfg.colorScheme || [];
                    const next = current.includes(color) ? current.filter(c => c !== color) : [...current, color];
                    setOne('colorScheme', next);
                  }}
                  className={`h-6 w-6 rounded border-2 ${(cfg.colorScheme || []).includes(color) ? 'border-primary' : 'border-transparent'}`}
                  style={{ background: color }} />
              ))}
            </div>
          </div>
        )}
        <div className="space-y-1">
          <div className="flex items-center justify-between">
            <Label className="text-[11px] font-normal">边框圆角</Label>
            <span className="text-[11px] text-muted-foreground">{Number(cfg.borderRadius) || 10}px</span>
          </div>
          <Slider aria-label="卡片圆角滑块" min={0} max={24} step={1} value={[Number(cfg.borderRadius) || 10]}
            onValueChange={([v]) => setOne('borderRadius', v)} />
        </div>
        {!isKpiCard && (
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <Label className="text-[11px] font-normal">图表区内边距（cardPadding）</Label>
              <span className="text-[11px] text-muted-foreground">{Number(cfg.cardPadding) || 0}px</span>
            </div>
            <Slider aria-label="图表区内边距滑块" min={0} max={48} step={1} value={[Number(cfg.cardPadding) || 0]}
              onValueChange={([v]) => setOne('cardPadding', v)} />
          </div>
        )}
      </div>

      {!AXISLESS_CHART_TYPES.has(chart.chart_type) && (
        <div className="space-y-3 border-t pt-3">
          <Label className="text-xs font-medium">坐标轴</Label>
          <div className="flex items-center justify-between">
            <Label className="text-xs font-normal">显示 X 轴</Label>
            <Switch aria-label="显示X轴" checked={cfg.showXAxis !== false} onCheckedChange={v => setOne('showXAxis', v)} />
          </div>
          <div className="space-y-1">
            <Label className="text-[11px] font-normal">X 轴标签旋转：{cfg.xAxisLabelRotate ? `${cfg.xAxisLabelRotate}°` : '自动'}</Label>
            <Slider aria-label="X轴标签旋转滑块" min={0} max={90} step={5} value={[Number(cfg.xAxisLabelRotate) || 0]}
              onValueChange={([v]) => setOne('xAxisLabelRotate', v)} />
          </div>
          <div className="flex items-center justify-between">
            <Label className="text-xs font-normal">显示 Y 轴</Label>
            <Switch aria-label="显示Y轴" checked={cfg.showYAxis !== false} onCheckedChange={v => setOne('showYAxis', v)} />
          </div>
          <div className="space-y-1">
            <Label className="text-[11px] font-normal">Y 轴名称</Label>
            <Input aria-label="Y轴名称" className="h-8 text-xs" value={cfg.yAxisName || ''} placeholder="可选轴标题"
              onChange={e => setOne('yAxisName', e.target.value)} />
          </div>
          <div className="flex items-center justify-between">
            <Label className="text-xs font-normal">显示网格线</Label>
            <Switch aria-label="显示网格线" checked={cfg.showGrid !== false} onCheckedChange={v => setOne('showGrid', v)} />
          </div>
        </div>
      )}

      <label className="block space-y-1 text-xs">{t("k_27e056d686")}<Input value={(cfg.colorScheme || []).join(', ')} placeholder={t("k_40bb65de1c")} onChange={e => onWidgetConfigChange(chart.id, 'colorScheme', e.target.value.split(',').map(s => s.trim()).filter(Boolean))} /></label>
    </div>
  );
}

/**
 * 控件样式面板。以前只读 `chart.config.widgetStyle`，两个后果：
 *  1. 面板显示的是“写死的回退值”（圆角 8 / 字号 14），与画布上字模的真实生效值不一致；
 *  2. 本图显式覆盖永远优先于字模（设拍口径），用户拖过滑块后再选字模就“没反应”，且无处可查。
 * 现在按「生效值 + 来源」展示，被本图钉住的键可逐项/一键释放回跟随字模。
 */
function StyleSettings({ chart, onWidgetConfigChange, base, visName }: {
  chart: any; onWidgetConfigChange: (id: number, key: string | Record<string, any>, value?: any) => void;
  /** 字模/主题包基线（不含本图覆盖）= resolveChartDesign().widget */
  base?: Record<string, any>; visName?: string;
}) {
  const ws = chart.config?.widgetStyle || {};
  const eff = (key: string, fallback?: any) => ws[key] ?? base?.[key] ?? fallback;
  const num = (key: string, fallback: number) => { const v = eff(key, fallback); return typeof v === 'number' && Number.isFinite(v) ? v : fallback; };
  // 本图显式写了哪些键（这些键会盖住字模，必须让用户看得见、能一键释放）
  const pinned = Object.keys(ws).filter(k => ws[k] !== undefined);
  const write = (next: Record<string, any>) => onWidgetConfigChange(chart.id, 'widgetStyle', next);
  const followOne = (key: string) => { const next = { ...ws }; delete next[key]; write(next); };

  const updateStyle = (key: string, value: any) => write({ ...ws, [key]: value });

  return (
    <div className="space-y-3">
      <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider flex items-center gap-1">
        <Paintbrush className="h-3 w-3" /> 样式设置
      </div>

      <div className="space-y-1.5 rounded-md border bg-muted/20 p-2">
        <p className="text-[10px] text-muted-foreground">
          基线来源：{visName ? `控件字模「${visName}」` : '主题包控件基线'}
          {pinned.length ? ' + 本图覆盖（优先于字模）' : '，本图未覆盖任何项'}。
        </p>
        {pinned.length > 0 && <div className="flex flex-wrap items-center gap-1">
          {pinned.map(k => <button key={k} type="button" title={t("k_05e33849c6")} onClick={() => followOne(k)}
            className="rounded-full bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-700 ring-1 ring-amber-500/30 hover:bg-amber-500/25">{k} ×</button>)}
          <Button variant="link" size="sm" className="h-auto p-0 text-[10px]" onClick={() => write({})}>{t("k_8d6285d591")}</Button>
        </div>}
      </div>

      {/* Background color */}
      <div className="space-y-1">
        <Label className="text-xs">{t("k_498e30003d")}</Label>
        <div className="flex items-center gap-2">
          <input type="color" value={eff('backgroundColor', '#ffffff')}
            onChange={e => updateStyle('backgroundColor', e.target.value)}
            className="w-7 h-7 rounded cursor-pointer border flex-shrink-0" />
          <Input className="h-7 text-xs font-mono flex-1"
            value={ws.backgroundColor || ''}
            onChange={e => updateStyle('backgroundColor', e.target.value || undefined)}
            placeholder={String(eff('backgroundColor', 'transparent'))} />
        </div>
      </div>

      {/* Text color */}
      <div className="space-y-1">
        <Label className="text-xs">{t("k_07f568dada")}</Label>
        <div className="flex items-center gap-2">
          <input type="color" value={eff('textColor', '#000000')}
            onChange={e => updateStyle('textColor', e.target.value)}
            className="w-7 h-7 rounded cursor-pointer border flex-shrink-0" />
          <Input className="h-7 text-xs font-mono flex-1"
            value={ws.textColor || ''}
            onChange={e => updateStyle('textColor', e.target.value || undefined)}
            placeholder={String(eff('textColor', 'inherit'))} />
        </div>
      </div>

      {/* Border color */}
      <div className="space-y-1">
        <Label className="text-xs">{t("k_84b640c803")}</Label>
        <div className="flex items-center gap-2">
          <input type="color" value={eff('borderColor', '#e5e7eb')}
            onChange={e => updateStyle('borderColor', e.target.value)}
            className="w-7 h-7 rounded cursor-pointer border flex-shrink-0" />
          <Input className="h-7 text-xs font-mono flex-1"
            value={ws.borderColor || ''}
            onChange={e => updateStyle('borderColor', e.target.value || undefined)}
            placeholder={String(eff('borderColor', '默认'))} />
        </div>
      </div>

      {/* Border width + style */}
      <div className="grid grid-cols-2 gap-2">
        <div className="space-y-1">
          <Label className="text-xs">{t("k_4cea9c737f")}</Label>
          <Input type="number" className="h-7 text-xs"
            value={ws.borderWidth ?? ''}
            onChange={e => updateStyle('borderWidth', e.target.value ? Number(e.target.value) : undefined)}
            placeholder={String(num('borderWidth', 1))} />
        </div>
        <div className="space-y-1">
          <Label className="text-xs">{t("k_d844547190")}</Label>
          <Select value={eff('borderStyle', 'solid')} onValueChange={v => updateStyle('borderStyle', v)}>
            <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="solid" className="text-xs">{t("k_165a7c4409")}</SelectItem>
              <SelectItem value="dashed" className="text-xs">{t("k_12c09d0341")}</SelectItem>
              <SelectItem value="dotted" className="text-xs">{t("k_1510a5c5e1")}</SelectItem>
              <SelectItem value="none" className="text-xs">{t("k_72077749f7")}</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>

      {/* Border radius */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_9978b8a700")}</Label>
          <span className="text-[10px] text-muted-foreground">{num('borderRadius', 8)}px{ws.borderRadius === undefined && base?.borderRadius !== undefined ? '（跟随字模）' : ''}</span>
        </div>
        <Slider min={0} max={32} step={1}
          value={[num('borderRadius', 8)]}
          onValueChange={([v]) => updateStyle('borderRadius', v)} />
      </div>

      {/* Padding */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_c13a3ad236")}</Label>
          <span className="text-[10px] text-muted-foreground">{typeof eff('padding', 8) === 'number' ? `${eff('padding', 8)}px` : String(eff('padding', 8))}</span>
        </div>
        <Slider min={0} max={40} step={2}
          value={[num('padding', 8)]}
          onValueChange={([v]) => updateStyle('padding', v)} />
      </div>

      {/* Font size */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_576ccdb1f1")}</Label>
          <span className="text-[10px] text-muted-foreground">{num('fontSize', 14)}px</span>
        </div>
        <Slider min={11} max={32} step={1}
          value={[num('fontSize', 14)]}
          onValueChange={([v]) => updateStyle('fontSize', v)} />
      </div>

      {/* Line height */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_b534c8636c")}</Label>
          <span className="text-[10px] text-muted-foreground">{num('lineHeight', 0) ? `${num('lineHeight', 0)}px` : '自动'}</span>
        </div>
        <Slider min={0} max={40} step={1}
          value={[num('lineHeight', 0)]}
          onValueChange={([v]) => updateStyle('lineHeight', v || undefined)} />
        <p className="text-[10px] text-muted-foreground">0 = 自动（跟随字号）</p>
      </div>

      {/* Control height — 接管多选框等内层写死高度，小尺寸控件才能真正缩小 */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_c00791396c")}</Label>
          <span className="text-[10px] text-muted-foreground">{num('height', 0) ? `${num('height', 0)}px` : '默认'}</span>
        </div>
        <Slider min={0} max={160} step={2}
          value={[num('height', 0)]}
          onValueChange={([v]) => updateStyle('height', v || undefined)} />
        <p className="text-[10px] text-muted-foreground">0 = 默认；不得低于当前控件类型的最小尺寸</p>
      </div>

      {/* Label width */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_563bafbe2e")}</Label>
          <span className="text-[10px] text-muted-foreground">{num('labelWidth', 0) ? `${num('labelWidth', 0)}px` : '自适应'}</span>
        </div>
        <Slider min={0} max={160} step={4}
          value={[num('labelWidth', 0)]}
          onValueChange={([v]) => updateStyle('labelWidth', v || undefined)} />
      </div>

      {/* Gap between label and control */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_043cefb678")}</Label>
          <span className="text-[10px] text-muted-foreground">{num('gap', 0) ? `${num('gap', 0)}px` : '默认'}</span>
        </div>
        <Slider min={0} max={24} step={1}
          value={[num('gap', 0)]}
          onValueChange={([v]) => updateStyle('gap', v || undefined)} />
      </div>

      {/* Font weight */}
      <div className="space-y-1">
        <Label className="text-xs">{t("k_b361526fa3")}</Label>
        <Select value={String(eff('fontWeight', 'normal'))} onValueChange={v => updateStyle('fontWeight', v)}>
          <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="normal" className="text-xs">常规 (400)</SelectItem>
            <SelectItem value="medium" className="text-xs">中等 (500)</SelectItem>
            <SelectItem value="semibold" className="text-xs">半粗 (600)</SelectItem>
            <SelectItem value="bold" className="text-xs">粗体 (700)</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {/* Opacity */}
      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <Label className="text-xs">{t("k_61b101b501")}</Label>
          <span className="text-[10px] text-muted-foreground">{Math.round(num('opacity', 1) * 100)}%</span>
        </div>
        <Slider min={0} max={100} step={5}
          value={[Math.round(num('opacity', 1) * 100)]}
          onValueChange={([v]) => updateStyle('opacity', v / 100)} />
      </div>

      {/* Box shadow */}
      <div className="space-y-1">
        <Label className="text-xs">{t("k_7cfeac8f06")}</Label>
        <Select value={base?.boxShadow && ws.boxShadow === undefined ? '__from_vis__' : (ws.boxShadow || 'none')} onValueChange={v => updateStyle('boxShadow', v === 'none' || v === '__from_vis__' ? undefined : v)}>
          <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
          <SelectContent>
            {!!base?.boxShadow && <SelectItem value="__from_vis__" className="text-xs">{t("k_5837bb2897")}</SelectItem>}
            <SelectItem value="none" className="text-xs">{t("k_72077749f7")}</SelectItem>
            <SelectItem value="0 1px 3px rgba(0,0,0,0.12)" className="text-xs">{t("k_fcb9a22f43")}</SelectItem>
            <SelectItem value="0 2px 8px rgba(0,0,0,0.15)" className="text-xs">{t("k_839de24a0c")}</SelectItem>
            <SelectItem value="0 4px 16px rgba(0,0,0,0.2)" className="text-xs">{t("k_b761b26732")}</SelectItem>
            <SelectItem value="0 8px 32px rgba(0,0,0,0.25)" className="text-xs">{t("k_ed9b465bae")}</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {/* Alignment (for widgets) */}
      {chart.chart_type?.startsWith('widget_') && (
        <div className="grid grid-cols-2 gap-2">
          <div className="space-y-1">
            <Label className="text-xs">{t("k_ba5af08d76")}</Label>
            <Select value={eff('verticalAlign', 'center')} onValueChange={v => updateStyle('verticalAlign', v)}>
              <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="flex-start" className="text-xs">{t("k_a9d35ab0a6")}</SelectItem>
                <SelectItem value="center" className="text-xs">{t("k_5009324782")}</SelectItem>
                <SelectItem value="flex-end" className="text-xs">{t("k_435b2d8982")}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <Label className="text-xs">{t("k_a42052bd0b")}</Label>
            <Select value={eff('horizontalAlign', 'center')} onValueChange={v => updateStyle('horizontalAlign', v)}>
              <SelectTrigger className="h-7 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="flex-start" className="text-xs">{t("k_413f8db65f")}</SelectItem>
                <SelectItem value="center" className="text-xs">{t("k_5009324782")}</SelectItem>
                <SelectItem value="flex-end" className="text-xs">{t("k_70fe40dec2")}</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </div>
      )}

      {/* Reset style button */}
      <Button variant="outline" size="sm" className="w-full h-7 text-xs"
        onClick={() => write({})}>
        清除本图覆盖（全部跟随字模）
      </Button>
    </div>
  );
}

function CanvasProperties({
  canvasSize, setCanvasSize, canvasBgColor, setCanvasBgColor,
  gridSize, setGridSize, scale, setScale, allCharts,
}: {
  canvasSize: { width: number; height: number };
  setCanvasSize: (s: { width: number; height: number }) => void;
  canvasBgColor: string;
  setCanvasBgColor: (c: string) => void;
  gridSize: number;
  setGridSize: (g: number) => void;
  scale: number;
  setScale: (s: number) => void;
  allCharts: any[];
}) {
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <Monitor className="h-4 w-4" />
        <span>{t("k_eba6b84294")}</span>
      </div>
      <Separator />

      <div className="space-y-3">
        <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">{t("k_94a6711f24")}</div>
        <div className="grid grid-cols-2 gap-2">
          <div className="space-y-1">
            <Label className="text-[10px] text-muted-foreground">宽度 (px)</Label>
            <Input type="number" className="h-7 text-xs" value={canvasSize.width}
              onChange={e => setCanvasSize({ ...canvasSize, width: Number(e.target.value) || CANVAS_WIDTH })} />
          </div>
          <div className="space-y-1">
            <Label className="text-[10px] text-muted-foreground">高度 (px)</Label>
            <Input type="number" className="h-7 text-xs" value={canvasSize.height}
              onChange={e => setCanvasSize({ ...canvasSize, height: Number(e.target.value) || CANVAS_HEIGHT })} />
          </div>
        </div>
        <div className="flex items-center justify-between text-xs text-muted-foreground bg-muted/50 rounded px-2 py-1.5">
          <span>{t("k_cde9b52b23")}</span>
          <span className="font-mono">{canvasSize.width} × {canvasSize.height} px</span>
        </div>
      </div>

      <Separator />

      <div className="space-y-3">
        <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider flex items-center gap-1">
          <Palette className="h-3 w-3" /> 背景
        </div>
        <div className="flex items-center gap-2">
          <input type="color" value={canvasBgColor || '#f5f5f5'}
            onChange={e => setCanvasBgColor(e.target.value)}
            className="w-8 h-8 rounded cursor-pointer border" />
          <Input className="h-7 text-xs font-mono flex-1" value={canvasBgColor || ''}
            onChange={e => setCanvasBgColor(e.target.value)}
            placeholder={t("k_e85bf62c12")} />
          <Button variant="outline" size="sm" className="h-7 text-xs flex-shrink-0"
            onClick={() => setCanvasBgColor('')}
          >{t("k_3d81345303")}</Button>
        </div>
      </div>

      <Separator />

      <div className="space-y-3">
        <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider flex items-center gap-1">
          <Grid3x3 className="h-3 w-3" /> 网格
        </div>
        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <Label className="text-xs">{t("k_1a38a1115d")}</Label>
            <span className="text-xs text-muted-foreground">{gridSize}px</span>
          </div>
          {/* 步进从 5px 一档改为 1px，下限从 10px 降到 2px：吸附格栅要能小幅调细 */}
          <Slider min={2} max={50} step={1} value={[gridSize]} onValueChange={([v]) => setGridSize(v)} />
        </div>
      </div>

      <Separator />

      <div className="space-y-3">
        <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">{t("k_12e2ed4d50")}</div>
        <div className="flex items-center justify-between">
          <span className="text-xs text-muted-foreground">{t("k_d962d98436")}</span>
          <span className="text-xs font-mono">{Math.round(scale * 100)}%</span>
        </div>
        <Slider min={20} max={200} step={5} value={[Math.round(scale * 100)]} onValueChange={([v]) => setScale(v / 100)} />
      </div>

      <Separator />

      <div className="space-y-2">
        <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">{t("k_ca8ffc3990")}</div>
        <div className="grid grid-cols-2 gap-2">
          <div className="bg-muted/50 rounded px-2 py-1.5">
            <div className="text-[10px] text-muted-foreground">{t("k_a66b71e29e")}</div>
            <div className="text-sm font-medium">{allCharts.filter(c => !c.chart_type?.startsWith('widget_')).length}</div>
          </div>
          <div className="bg-muted/50 rounded px-2 py-1.5">
            <div className="text-[10px] text-muted-foreground">{t("k_f17e504804")}</div>
            <div className="text-sm font-medium">{allCharts.filter(c => c.chart_type?.startsWith('widget_')).length}</div>
          </div>
        </div>
      </div>

      <p className="text-[10px] text-muted-foreground leading-relaxed">
        从左侧组件库拖入图表或控件到画布（也可点击添加）。点击画布上的元素可编辑其属性，按 Delete 键删除选中元素。所有操作暂存本地，点击「保存」提交。
      </p>
    </div>
  );
}
