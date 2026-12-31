import { useState, useMemo, useEffect, useRef } from 'react';
import { Maximize2, BarChart3, Table, Code, Download } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Badge } from '@/components/ui/badge';
import { Dialog, DialogContent } from '@/components/ui/dialog';
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu';
import DashboardChart, { ChartIcon, CHART_TYPES, CHART_TYPE_CATEGORIES, chartTypeLabel, chartCategoryLabel } from './DashboardChart';
import type { ChartTypeItem } from './DashboardChart';
import MapHeatmap, { detectGeoColumns } from './MapHeatmap';
import SqlCard from './SqlCard';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { useChartDesign } from '@/hooks/useChartDesign';
import { visualConfig } from '@/lib/dashboardDesign';
import { useMotion } from '@/hooks/useMotion';
import { g2Animate } from '@/lib/motion';
import { inferChartFields, type ChartFieldHints } from '@/lib/chartFields';
import * as XLSX from 'xlsx';
import html2canvas from 'html2canvas';
import { toast } from '@/lib/toast';

interface Props {
  data: {
    columns: string[];
    rows: any[];
  };
  defaultType?: string;
  /** 生成该数据的查询 SQL(可选);提供时卡片内展示 SQL 视图 */
  sql?: string;
  /** 服务端随图表数据下发的字段角色提示(如时间列)——推断口径与取数/校验同源，不重猜 */
  fieldHints?: ChartFieldHints;
  /** 图上下钻: 点击图形元素时回传生成的下钻问题(不传则不启用) */
  onDrill?: (question: string) => void;
}

// 与看板共用同一套图表类型(系统新增/删减自动同步);排除看板参数控件(非取数图表);
// 另加 chat 专属「地图热力」(复用 UI 字模库地图瓦片 + 热力层,展示地理分布热力)
// label 留空：文案渲染期经 typeLabelOf 解析（模块顶层常量会冻结语言）
const MAP_HEAT_ITEM: ChartTypeItem = { value: 'map_heat', label: '', icon: 'Map', category: 'geo' };
const PICKABLE: ChartTypeItem[] = [...CHART_TYPES.filter(t => t.category !== 'widget'), MAP_HEAT_ITEM];
const VALID_TYPES = new Set(PICKABLE.map(t => t.value));

// 历史消息兼容别名(LLM 旧契约/看板外叫法)
const TYPE_ALIASES: Record<string, string> = {
  column: 'bar', table: 'bar',
  map: 'map_heat', heatmap_map: 'map_heat', geo_heatmap: 'map_heat', map_heatmap: 'map_heat',
};

export function resolveChartType(llmType?: string): string {
  if (!llmType || llmType === 'table') return 'bar';
  const alias = TYPE_ALIASES[llmType];
  if (alias && !VALID_TYPES.has(llmType)) return alias;
  return VALID_TYPES.has(llmType) ? llmType : 'bar';
}

/**
 * 带降级标记的图型解析（新代码请用这个）。
 *
 * `resolveChartType` 的“认不出就退柱状图”必须保留：历史消息里的旧图型名不能回放成空白。
 * 但它不能继续**静默**（雷达图被画成柱子，用户只会怀疑数据错了）。本函数把“被替换”
 * 这件事回传给调用方，卡片上要显式说出来；新链路的同类校验已在服务端 render_chart 里
 * 提前拒收并回原因，不会再走到这一步。
 */
export function resolveChartTypeSafe(llmType?: string): { type: string; requested: string; degraded: boolean } {
  const requested = (llmType || '').trim();
  const type = resolveChartType(requested || undefined);
  // 没给图型 = 按默认柱状渲染（历史行为，不算替换）；给了但被归一/兜底 = 可见的降级
  return { type, requested, degraded: !!requested && requested !== type };
}

// ── 图上下钻：把 G2 的点击 datum 还原成「可读的下钻条件」 ────────────────
// G2 的 `element:click` 给的 `event.data.data` 可能是**数组**（线/面积等整条 mark 对应多个 datum，
// 官方 elementSelect 也是 `data.data.slice(0, 1)` 这样用）。历史缺陷：按单条对象取字段，
// 数组落到 `Object.entries` 兜底 → 问题文本渲染成「0=[object Object] 且 1=[object Object]」。

const isRowObject = (v: unknown): v is Record<string, any> =>
  !!v && typeof v === 'object' && !Array.isArray(v);

/** 下钻条件里的值文本：任何形态都不许渲染成 `[object Object]`；取不到可读文本返回 null。 */
export function drillValueText(v: unknown): string | null {
  if (v === null || v === undefined) return null;
  if (typeof v === 'number') return Number.isFinite(v) ? String(v) : null;
  if (typeof v === 'boolean' || typeof v === 'bigint') return String(v);
  if (typeof v === 'string') return v.trim() ? v.trim() : null;
  if (v instanceof Date) return v.toISOString().slice(0, 19).replace('T', ' ');
  try {
    const s = JSON.stringify(v);
    if (!s || s === '{}' || s === '[]') return null;
    return s.length > 60 ? `${s.slice(0, 60)}…` : s;
  } catch {
    return null;
  }
}

/**
 * 按值在数据里定位被点击的原始行。
 *
 * 部分图型（饼/漏斗/玫瑰/树/词云…）把列名改写成中转字段（name/value/action/pv…），
 * datum 的键名对不上 columns；此时按值匹配还原，**命中列最多且唯一**才认，歧义不猜（宁缺勿错）。
 */
export function restoreDrillRow(
  item: Record<string, any>, columns: string[], rows: any[],
): Record<string, any> | null {
  const values = new Set<string>();
  for (const v of Object.values(item)) {
    const text = drillValueText(v);
    if (text !== null) values.add(text);
  }
  if (!values.size) return null;
  let best: Record<string, any> | null = null;
  let bestHits = 0;
  let ambiguous = false;
  for (const r of rows) {
    if (!isRowObject(r)) continue;
    let hits = 0;
    for (const c of columns) {
      const text = drillValueText(r[c]);
      if (text !== null && values.has(text)) hits += 1;
    }
    if (hits > bestHits) { best = r; bestHits = hits; ambiguous = false; }
    else if (hits === bestHits && hits > 0) ambiguous = true;
  }
  if (!best || bestHits === 0 || ambiguous) return null;
  return best;
}

/** 把点击 datum 归一为「原始行数组」：键名对得上 columns 的直接用，对不上的按值还原。 */
export function drillRowsOf(
  datum: unknown, columns: string[], rows: any[],
): Record<string, any>[] {
  const items = (Array.isArray(datum) ? datum : [datum]).filter(isRowObject);
  return items.map(it => (
    columns.some(c => c in it) ? it : (restoreDrillRow(it, columns, rows) || it)
  ));
}

/**
 * 选出可作为下钻条件的维度列：只保留「被点到的这些行取值相同且可读」的列。
 * 点的是一组（多条 datum）时，取值不一致的列（如折线上的时间点）不当条件 —— 不猜用户点了哪个点。
 */
export function drillConditions(
  rowsOf: Record<string, any>[], candidates: string[],
): string[] {
  const conds: string[] = [];
  for (const c of candidates) {
    if (!c || c.startsWith('_')) continue;
    const texts = rowsOf.map(r => drillValueText(r[c]));
    // 有行取不到值 / 取值不一致 → 不作为条件（不编造）
    if (texts.some(t => t === null)) continue;
    const first = texts[0] as string;
    if (!texts.every(t => t === first)) continue;
    conds.push(`${c}=${first}`);
    if (conds.length >= 3) break;
  }
  return conds;
}

export default function ChartPicker({ data, defaultType, sql, fieldHints, onDrill }: Props) {
  const { t } = useTranslation(['data', 'common']);
  // 图型业务名：地图热力是 chat 专属（data 包），其余与看板同源（dashboard 包）
  const typeLabelOf = (v: string) => (v === 'map_heat' ? t('chartPicker.mapHeat') : chartTypeLabel(v));
  const columns = data?.columns || [];
  const rows = data?.rows || [];
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const tableContainerRef = useRef<HTMLDivElement>(null);

  // 与内置管线结果卡片同构的三视图:图表/明细/SQL(无 SQL 时不展示 SQL 页)
  const [view, setView] = useState<'chart' | 'table' | 'sql'>('chart');
  const [chartType, setChartType] = useState(() => resolveChartType(defaultType));
  const [xCol, setXCol] = useState('');
  const [yCol, setYCol] = useState('');
  const [seriesCol, setSeriesCol] = useState('');
  const [selectedSeries, setSelectedSeries] = useState<string[]>([]);
  const [fullscreen, setFullscreen] = useState(false);

  // 经纬度识别:列名明确含经纬度且 LLM 未指定图型时,默认地图热力展示(可手动切换;
  // 仅取值范围兜底识别的不自动切换,避免普通数值列被误当经纬度)
  const geoCols = useMemo(() => detectGeoColumns(data?.columns || [], data?.rows || []), [data?.columns, data?.rows]);
  const autoMapRef = useRef(false);
  useEffect(() => {
    if (autoMapRef.current || defaultType) return;
    if (!geoCols.nameMatched) return;
    autoMapRef.current = true;
    setChartType('map_heat');
  }, [geoCols, defaultType]);

  useEffect(() => {
    if (defaultType) setChartType(resolveChartType(defaultType));
  }, [defaultType]);

  const numericCols = useMemo(
    () => columns.filter((c: string) => rows.length > 0 && typeof rows[0][c] === 'number'),
    [columns, rows],
  );
  const stringCols = useMemo(
    () => columns.filter((c: string) => rows.length > 0 && typeof rows[0][c] === 'string'),
    [columns, rows],
  );

  // 字段映射：图型 + 数据形状 + 服务端提示共同决定。历史缺陷是"基数最大的字符串列当 X"，
  // 于是「时间×对象×数量」的数据被画成「X=对象、分组=时间」，时序图与标题意图正好相反 ——
  // 时序/趋势图型必须把时间列放到 X 轴上（见 lib/chartFields）。
  const fieldMapping = useMemo(
    () => inferChartFields(columns, rows, chartType, fieldHints),
    [columns, rows, chartType, fieldHints],
  );
  // 用户手动改过字段就不再用自动推断覆盖；切换图型视为重新要默认映射
  const manualFieldsRef = useRef(false);
  useEffect(() => {
    if (manualFieldsRef.current) return;
    setXCol(fieldMapping.xCol);
    setYCol(fieldMapping.yCol);
    setSeriesCol(fieldMapping.groupCol);
  }, [fieldMapping.xCol, fieldMapping.yCol, fieldMapping.groupCol]);

  // 系列列变了就清空系列筛选：旧勾选的名字在新系列里可能不存在，留着会让图表空掉
  useEffect(() => { setSelectedSeries([]); }, [seriesCol]);

  const x = xCol || stringCols[0] || columns[0] || '';
  const y = yCol || numericCols[0] || columns[1] || '';

  const seriesValues = useMemo(() => {
    if (!seriesCol) return [];
    return [...new Set(rows.map(r => String(r[seriesCol])))].sort();
  }, [rows, seriesCol]);

  const filteredRows = useMemo(() => {
    let result = rows;
    if (seriesCol && selectedSeries.length > 0) {
      const set = new Set(selectedSeries);
      result = result.filter(r => set.has(String(r[seriesCol])));
    }
    return result;
  }, [rows, seriesCol, selectedSeries]);

  const hasSeries = seriesCol && seriesValues.length > 1;

  // 图上下钻:点击图形元素 → 生成下钻问题(调用方预填输入框,用户确认后发送)
  const onChartDrill = (datum: Record<string, any> | Record<string, any>[]) => {
    if (!onDrill) return;
    const rowsOf = drillRowsOf(datum, columns, filteredRows);
    if (!rowsOf.length) {
      // 没拿到任何可读的行：显式告知，不拿空条件的问题糊过去
      toast.error(t('chartPicker.drillNoDatum'));
      return;
    }
    const target = y ? t('chartPicker.drillTargetCol', { col: y }) : t('chartPicker.drillTargetMetric');
    // 条件列：X → 分组 → 其余维度列（数值列不当条件：按数值过滤会把下钻锁死）。
    // 只取被点到的这些行取值相同的列 —— 点的是一组时不猜用户点了哪个点
    const candidates = [x, seriesCol, ...stringCols]
      .filter((c, i, arr) => !!c && c !== y && arr.indexOf(c) === i);
    const conds = drillConditions(rowsOf, candidates);
    if (!conds.length) {
      // 取不到可读维度值（如图型把列名改写成中转字段且无法还原）：
      // 不编造条件，显式告知 + 给不带条件的下钻问题
      toast.warning(t('chartPicker.drillNoCondNotice'));
      onDrill(t('chartPicker.drillQuestionNoCond', { target }));
      return;
    }
    onDrill(t('chartPicker.drillQuestion', {
      cond: conds.join(t('chartPicker.drillJoin')),
      target,
    }));
  };

  // 图表样式跟随 UI 字模库主题包 —— 统一走 useChartDesign 管线（色板/卡片/线型/轴线，
  // 见 ui-vis-library-style.md)；library 另用于字模加载失败的显式降级提示
  const library = useVisLibrary();
  const { chartStyle } = useChartDesign();
  // 出现效果与配色同源但相互独立：Chat 面走「用户偏好 > 系统默认」（不传 board）
  const { motion, cssVars } = useMotion();
  const motionAnimate = g2Animate(motion.chart);
  const styled = useMemo(
    () => chartStyle({ xCol: x, yCol: y, groupCol: seriesCol || undefined }, chartType),
    [chartStyle, chartType, x, y, seriesCol],
  );

  // 字模库未加载/加载失败时图表只能回退默认样式 —— 显式提示 + 可重试，不静默掩盖
  // （与看板同口径：样式缺失是可见的降级，用户要能知道并修复）
  const libraryNotice = library.error ? (
    <p role="alert" className="mb-2 text-xs text-muted-foreground">
      {t('chartPicker.libraryMissing')}
      <Button variant="link" size="sm" className="h-auto px-1 text-xs" onClick={() => void library.refresh()}>{t('common:action.retry')}</Button>
    </p>
  ) : null;

  const chartOptions = PICKABLE;

  // 图型名不被支持却仍能回放（历史契约/旧别名）：把“已换图型”说出来，不静默换掉。
  // 只看首次请求的图型（用户在下拉里自己改选不算降级）。
  const typeDegraded = useMemo(() => {
    const r = resolveChartTypeSafe(defaultType);
    return r.degraded ? r : null;
  }, [defaultType]);
  const degradedLabel = typeDegraded ? typeLabelOf(typeDegraded.type) : chartTypeLabel('bar');

  // 地图类图型(chat)统一走字模库瓦片热力(MapHeatmap):china_map/world_map 的 G2 底图
  // 依赖外网 topo 资源常不可达,且不复用字模库瓦片 —— 这里统一复用瓦片 + 地名/经纬度定位
  const isMapChart = chartType === 'map_heat' || chartType === 'china_map' || chartType === 'world_map';
  // 图型携带的范围语义:「中国地图」拟合中国,不能因为数据里有美国就把视图中心拉到非洲
  const mapScope = chartType === 'china_map' ? 'china' : chartType === 'world_map' ? 'world' : 'auto';

  if (columns.length < 2 || rows.length === 0) return null;

  const typeSelect = (
    <Select value={chartType} onValueChange={(v) => { manualFieldsRef.current = false; setChartType(v); }}>
      <SelectTrigger className="w-[170px] h-8">
        <SelectValue />
      </SelectTrigger>
      <SelectContent className="max-h-[70vh]">
        {CHART_TYPE_CATEGORIES.map(cat => {
          const opts = chartOptions.filter(o => o.category === cat.key);
          if (!opts.length) return null;
          return (
            <SelectGroup key={cat.key}>
              <SelectLabel className="text-[10px] text-muted-foreground">{chartCategoryLabel(cat.key)}</SelectLabel>
              {opts.map(opt => (
                <SelectItem key={opt.value} value={opt.value}>
                  <span className="inline-flex items-center gap-1.5">
                    <ChartIcon name={opt.icon} className="h-3.5 w-3.5 shrink-0" />
                    {typeLabelOf(opt.value)}
                  </span>
                </SelectItem>
              ))}
            </SelectGroup>
          );
        })}
      </SelectContent>
    </Select>
  );

  const controlsBlock = (
    <div className="space-y-3" data-export-strip>
      <div className="flex gap-2 items-center flex-wrap">
        {typeSelect}

        <span className="text-xs text-muted-foreground">X:</span>
        <Select value={x} onValueChange={(v) => {
          manualFieldsRef.current = true;
          setXCol(v);
          if (v === seriesCol) setSeriesCol('');
        }}>
          <SelectTrigger className="w-[120px] h-8">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {columns.map((c: string) => (
              <SelectItem key={c} value={c}>{c}</SelectItem>
            ))}
          </SelectContent>
        </Select>

        <span className="text-xs text-muted-foreground">Y:</span>
        <Select value={y} onValueChange={(v) => { manualFieldsRef.current = true; setYCol(v); }}>
          <SelectTrigger className="w-[120px] h-8">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {numericCols.map((c: string) => (
              <SelectItem key={c} value={c}>{c}</SelectItem>
            ))}
          </SelectContent>
        </Select>

        <span className="text-xs text-muted-foreground">{t('chartPicker.groupLabel')}</span>
        <Select value={seriesCol || '__none__'} onValueChange={(v) => {
          manualFieldsRef.current = true;
          setSeriesCol(v === '__none__' ? '' : v);
          setSelectedSeries([]);
        }}>
          <SelectTrigger className="w-[120px] h-8">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__none__">{t('common:label.none')}</SelectItem>
            {stringCols.filter(c => c !== x).map((c: string) => (
              <SelectItem key={c} value={c}>{c}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {hasSeries && (
        <div className="flex gap-1 flex-wrap items-center">
          <span className="text-xs text-muted-foreground mr-1">{t('chartPicker.filterLabel')}</span>
          <Badge
            variant={selectedSeries.length === 0 ? 'default' : 'outline'}
            className="cursor-pointer"
            onClick={() => setSelectedSeries([])}
          >
            {t('common:label.all')}
          </Badge>
          {seriesValues.map(sv => {
            const active = selectedSeries.length === 0 || selectedSeries.includes(sv);
            return (
              <Badge
                key={sv}
                variant={active ? 'default' : 'outline'}
                className={`cursor-pointer ${active ? '' : 'opacity-50'}`}
                onClick={() => {
                  if (selectedSeries.length === 0) setSelectedSeries([sv]);
                  else if (selectedSeries.includes(sv)) setSelectedSeries(selectedSeries.filter(s => s !== sv));
                  else setSelectedSeries([...selectedSeries, sv]);
                }}
              >
                {sv}
              </Badge>
            );
          })}
        </div>
      )}
    </div>
  );

  // 导出功能
  const exportToExcel = () => {
    const ws = XLSX.utils.json_to_sheet(rows);
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, 'Data');
    XLSX.writeFile(wb, `${sql ? 'query_result' : 'data'}.xlsx`);
  };

  const exportToCSV = () => {
    const ws = XLSX.utils.json_to_sheet(rows);
    const csv = XLSX.utils.sheet_to_csv(ws);
    const blob = new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${sql ? 'query_result' : 'data'}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const exportChartToPNG = async () => {
    if (!chartContainerRef.current) return;
    try {
      const canvas = await html2canvas(chartContainerRef.current, {
        backgroundColor: styled.visual.viewBg || '#ffffff',
        scale: 2,
        // useCORS 必须开：默认 allowTaint 会把跨域瓦片直接画进画布，画布随即被污染，
        // 下一句 toDataURL 抛 SecurityError —— 表现就是"点了导出什么都没发生"。
        // 高德/Carto 等瓦片都回 Access-Control-Allow-Origin: *，走 CORS 拿得到像素。
        useCORS: true,
      });
      const url = canvas.toDataURL('image/png');
      const a = document.createElement('a');
      a.href = url;
      a.download = `${sql ? 'query_chart' : 'chart'}.png`;
      a.click();
    } catch (e) {
      console.error('Export failed:', e);
      // 失败必须让用户看见：只 console.error 会被当成"导出按钮坏了"
      // （与报告导出的快照占位说明同口径，见 lib/reportExport）
      toast.error(t('chartPicker.exportPngFailed'), {
        description: t('chartPicker.exportPngFailedDesc'),
      });
    }
  };

  return (
    <div className="mt-3">
      {/* data-export-strip: 图表明细/SQL 页签与本页导出下拉都是交互入口，
          静态文件里没有可点的页签，留下文字只会让导出结果像坏了。 */}
      <div className="flex items-center justify-between mb-2" data-export-strip>
        <Tabs value={view} onValueChange={(v) => setView(v as any)}>
          <TabsList>
            <TabsTrigger value="chart"><BarChart3 className="h-4 w-4 mr-1" />{t('chartPicker.viewChart')}</TabsTrigger>
            <TabsTrigger value="table"><Table className="h-4 w-4 mr-1" />{t('chartPicker.viewTable')}</TabsTrigger>
            {sql && <TabsTrigger value="sql"><Code className="h-4 w-4 mr-1" />SQL</TabsTrigger>}
          </TabsList>
        </Tabs>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="outline" size="sm" className="h-7 text-xs">
              <Download className="h-3 w-3 mr-1" />{t('common:action.export')}
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-32">
            <DropdownMenuItem onClick={exportToExcel}>Excel</DropdownMenuItem>
            <DropdownMenuItem onClick={exportToCSV}>CSV</DropdownMenuItem>
            <DropdownMenuItem onClick={exportChartToPNG}>{t('chartPicker.exportPng')}</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      {view === 'chart' && <>
        {libraryNotice}
        {typeDegraded && (
          <p role="alert" className="mb-2 text-xs text-muted-foreground">
            {t('chartPicker.degradedNote', { requested: typeDegraded.requested, actual: degradedLabel })}
          </p>
        )}
        {isMapChart ? (
          <>
            <div className="flex gap-2 items-center flex-wrap" data-export-strip>
              {typeSelect}
              <Button variant="ghost" size="sm" className="ml-auto" onClick={() => setFullscreen(true)}>
                <Maximize2 className="h-4 w-4" />
              </Button>
            </div>
            <div ref={chartContainerRef}>
              <MapHeatmap data={{ columns, rows: filteredRows }} scope={mapScope} />
            </div>
          </>
        ) : (
          <>
            {controlsBlock}
            <div className="relative mt-3" ref={chartContainerRef}>
              <div className="h-[360px]" style={{ ...cssVars, background: visualConfig(styled.config).cardBg || undefined }}>
                <DashboardChart chartType={chartType} data={{ columns, rows: filteredRows }} config={styled.config} visual={styled.visual} onDrill={onDrill ? onChartDrill : undefined} motionAnimate={motionAnimate} />
              </div>
              <Button
                variant="ghost"
                size="sm"
                className="absolute top-1 right-1"
                onClick={() => setFullscreen(true)}
              >
                <Maximize2 className="h-4 w-4" />
              </Button>
            </div>
          </>
        )}
      </>}

      {view === 'table' && (
        <div className="overflow-auto max-h-[400px] mt-1" ref={tableContainerRef}>
          <table className="w-full text-xs">
            <thead>
              <tr className="border-b bg-muted/50">
                {columns.map((c: string) => (
                  <th key={c} className="h-8 px-3 text-left align-middle font-medium text-muted-foreground">{c}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, 200).map((row: any, i: number) => (
                <tr key={i} className="border-b hover:bg-muted/50">
                  {columns.map((c: string) => (
                    <td key={c} className="px-3 py-1.5">{String(row[c] ?? '')}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {view === 'sql' && sql && (
        <SqlCard code={sql} maxHeight={400} />
      )}

      <Dialog open={fullscreen} onOpenChange={setFullscreen}>
        <DialogContent className="max-w-[95vw] max-h-[95vh] h-[95vh]">
          <div className="flex flex-col h-full">
            {isMapChart ? (
              <>
                <div className="flex gap-2 items-center flex-wrap">{typeSelect}</div>
                <MapHeatmap data={{ columns, rows: filteredRows }} height={520} scope={mapScope} />
              </>
            ) : (
              <>
                {controlsBlock}
                <div className="relative flex-1 mt-3 min-h-0" style={{ ...cssVars, background: visualConfig(styled.config).cardBg || undefined }}>
                  <DashboardChart chartType={chartType} data={{ columns, rows: filteredRows }} config={styled.config} visual={styled.visual} onDrill={onDrill ? onChartDrill : undefined} motionAnimate={motionAnimate} />
                </div>
              </>
            )}
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
