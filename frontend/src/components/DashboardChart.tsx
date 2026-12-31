import { memo, lazy, Suspense, useRef, useEffect, useMemo, useState } from 'react';
import { Chart } from '@antv/g2';
import { toast } from '@/lib/toast';
import * as topojson from 'topojson-client';
import {
  BarChart3, TrendingUp, PieChart, Activity, Circle, Webhook, Filter, ArrowDownUp,
  Type, Table, Hash, Gauge, LineChart, BarChart, AreaChart, Calendar,
  Grid3x3, Box, Aperture, ArrowRightLeft, GitBranch, LayoutGrid,
  Flower2, Target, Cloud, Map, List, ListChecks, Sliders,
  Search, RotateCcw, Download, Trophy, Play, Pause, ArrowUpRight, ArrowDownRight,
} from 'lucide-react';
import { useEffectiveTheme, IS_DARK } from '../stores/themeStore';
import { Label } from '@/components/ui/label';
import { useDashboardStore } from '../stores/dashboardStore';
import AnimatedTimeChart from './AnimatedTimeChart';
import DecisionWidget from './decision/DecisionWidget';
import {
  badgeFlagRulesOf, badgePillToneStyle, badgeToneOf, badgeToneStyle, cellBadgeRulesOf, chartDataKey, filterTableRows,
  fontFamilyValue, isFlagOn, kpiCardModel, kpiConfigOf, pageSizeOf, tableRowFiltersOf,
  visibleTableColumns, chartCanvasBackground, type LocalVisual,
} from '@/lib/dashboardDesign';
import { useDashboardRenderMode } from '@/lib/dashboardRenderMode';
import { applyG2Animate } from '@/lib/motion';
import { applyFieldFormats } from '@/lib/fieldFormat';
import { placeholderOfShape, shapeOfControl } from '@/lib/dashboardParamAssembly';
import { readChartPalette, readToken } from '@/lib/chartTheme';
import i18n from '@/i18n';
import { t as i18nTr } from '@/i18n/runtime';
import {
  CUSTOM_PRESET, enabledPresets, effectiveGranularity, formatTime,
  fromInputValue, maxEndFor, presetLabel, resolvePreset, toInputValue, type TimeGranularity,
} from '@/lib/timePresets';
import { useTranslation } from 'react-i18next';
import { isTimeColumn } from '@/lib/chartFields';

// 钻取弹窗页仅点击下钻时才打开：按需加载，避免把弹窗页及其编辑器/路由依赖拖进首屏静态图。
const ModalPage = lazy(() => import('./ModalPage'));

// 时间列判定与字段推断共用一份实现（lib/chartFields）：渲染侧与推断侧口径分裂时，
// 会出现"字段推断觉得不是时间列、渲染又当时间轴处理"的错位。
export { isTimeColumn };

// Lucide icon map for chart types
const CHART_ICON_MAP: Record<string, React.ComponentType<any>> = {
  BarChart3, TrendingUp, PieChart, Activity, Circle, Webhook, Filter, ArrowDownUp,
  Type, Table, Hash, Gauge, LineChart, BarChart, AreaChart, Calendar,
  Grid3x3, Box, Aperture, ArrowRightLeft, GitBranch, LayoutGrid,
  Flower2, Target, Cloud, Map, List, ListChecks, Sliders,
  Search, RotateCcw, Download, Trophy, Play, Pause,
};

export function ChartIcon({ name, className }: { name: string; className?: string }) {
  const Icon = CHART_ICON_MAP[name];
  if (!Icon) return <Circle className={className} />;
  return <Icon className={className} />;
}

/**
 * 服务端随取数结果回传的分页事实（`dataset_service` 生成，前端不得自行反推）。
 *
 * 为什么由服务端而不是前端判定：能不能翻页、翻到第几页、能不能跳页，全部由
 * 数据集是否声明「支持分页」与实际取数通道决定；前端拿行数反推会把首页当成全量
 * （旧伪分页缺陷的根因）。
 * - mode='offset'：SQL 通道 LIMIT/OFFSET，页号可随机定位（can_jump=true）；
 * - mode='cursor'：ES 通道 search_after 游标（集群无 PIT，只能顺序往后翻，can_jump=false）。
 */
export interface ChartPaging {
  mode: 'offset' | 'cursor';
  page_size: number;
  page_num: number;
  total: number | null;
  can_jump: boolean;
  /**
   * 行序是否确定（服务端正文最外层有 ORDER BY）。
   * SQL 通道缺它时 `LIMIT n OFFSET m` 的行序由引擎自定，相邻页会重行/漏行；
   * ES 游标通道恒为 true（`_doc` 全序 tiebreaker）。缺省按 true 处理（旧结果无此键）。
   */
  stable_order?: boolean;
}

export interface ChartLabelMap {
  columns?: Record<string, string>;
  values?: Record<string, string>;
}

/** 归一 label_map（兼容后端偶发下发 JSON 字符串），无有效内容返回 null。 */
export function normalizeLabelMap(raw: unknown): ChartLabelMap | null {
  let cur: unknown = raw;
  if (typeof cur === 'string') {
    try { cur = JSON.parse(cur); } catch { return null; }
  }
  if (!cur || typeof cur !== 'object' || Array.isArray(cur)) return null;
  const o = cur as Record<string, any>;
  const columns = o.columns && typeof o.columns === 'object' && !Array.isArray(o.columns) ? o.columns : undefined;
  const values = o.values && typeof o.values === 'object' && !Array.isArray(o.values) ? o.values : undefined;
  if (!columns && !values) return null;
  return { columns, values };
}

/** 表值单元格/类目轴显示映射：只映射非空字符串键（绝不把数值 1 映射成枚举标签）。 */
export function mapDisplayText(val: unknown, labelMap?: ChartLabelMap | null): string {
  const s = val == null ? '' : String(val);
  if (typeof val === 'string' && labelMap?.values && Object.prototype.hasOwnProperty.call(labelMap.values, val)) {
    const hit = labelMap.values[val];
    if (typeof hit === 'string' && hit) return hit;
  }
  return s;
}

function mapLegendText(val: unknown, labelMap?: ChartLabelMap | null): string {
  if (typeof val === 'string') {
    const v = labelMap?.values?.[val];
    if (typeof v === 'string' && v) return v;
    const c = labelMap?.columns?.[val];
    if (typeof c === 'string' && c) return c;
  }
  return val == null ? '' : String(val);
}

const isPlainObj = (v: unknown): v is Record<string, any> => v !== null && typeof v === 'object' && !Array.isArray(v);

/**
 * B1 显示层映射：只包 `axis.x.labelFormatter`（类目轴）与 `legend` 的颜色图例 formatter，并递归子 view。
 * - 不改 datum/row 原值（tooltip/下钻/筛选仍拿原始值），先映射再调原 formatter（保留截断逻辑）；
 * - **不动 `axis.y`**（数值刻度 1/0 不能被枚举标签污染）；
 * - 无 label_map 时原样返回入参 spec（引用不变，零变化）。
 */
export function applyLabelMapToG2Spec(spec: any, labelMap?: ChartLabelMap | null): any {
  if (!spec || typeof spec !== 'object' || !labelMap) return spec;
  if (!Object.keys(labelMap.columns || {}).length && !Object.keys(labelMap.values || {}).length) return spec;

  const wrapAxis = (prev: unknown) => (v: any) => {
    // x 轴刻度可能是枚举 code/中文标签（values），也可能是多指标转置后的列名/中文列头（columns）
    const mapped = typeof v === 'string' ? mapLegendText(v, labelMap) : v;
    return typeof prev === 'function' ? (prev as (x: unknown) => string)(mapped) : mapped;
  };
  const wrapLegend = (prev: unknown) => (v: any) => {
    const mapped = mapLegendText(v, labelMap);
    return typeof prev === 'function' ? (prev as (x: unknown) => string)(mapped) : mapped;
  };

  const visit = (node: any): any => {
    if (!node || typeof node !== 'object' || Array.isArray(node)) return node;
    const next: any = { ...node };
    if (isPlainObj(node.axis) && isPlainObj(node.axis.x)) {
      next.axis = { ...node.axis, x: { ...node.axis.x, labelFormatter: wrapAxis(node.axis.x.labelFormatter) } };
    }
    if (isPlainObj(node.legend)) {
      const lg: any = { ...node.legend };
      if (isPlainObj(lg.color)) {
        lg.color = { ...lg.color, labelFormatter: wrapLegend(lg.color.labelFormatter) };
      } else if (lg.color !== false) {
        lg.labelFormatter = wrapLegend(lg.labelFormatter);
      }
      next.legend = lg;
    }
    if (Array.isArray(node.children)) next.children = node.children.map(visit);
    return next;
  };
  return visit(spec);
}

interface Props {
  chartType: string;
  data: {
    columns: string[];
    rows: any[];
    /** 服务端行总数（仅分页取数时回） */
    total?: number;
    /** 行数撞到服务端上限：结果不是全量，必须显式提醒 */
    truncated?: boolean;
    /**
     * 服务端声明「本次没按页取数，返回的就是全部行」（统计型数据集走这条）。
     * 有它才知道缓存里的行是完整结果，不必再补一次重查；缺它就只能当成状态未知。
     */
    unpaged?: boolean;
    paging?: ChartPaging;
    /**
     * 列名 → 字段显示格式令牌（数据集 `field_config.display_format` 声明，服务端随取数
     * 结果下发）。格式跟数据走、不复制进图表 config：后者会让每张图各持一份第二事实源
     * （改一次要重挂每张图，看板「从数据集引入」时还会被静默丢掉）。
     */
    field_formats?: Record<string, string>;
  };
  config?: Record<string, any>;
  style?: React.CSSProperties;
  loading?: boolean;
  chartId?: number;
  /** 该图所属看板：刷新/分页/查询按钮都要按它发起 POST（宿主可同时呈现多个看板的图表） */
  dashboardId?: number;
  /** 业务名：仅用于失败提示文案，store 未登记该看板时也能报出图名而非裸 id */
  chartName?: string;
  visual?: LocalVisual;
  draft?: boolean;
  /**
   * 图上下钻: 点击图形元素时回传被点到的原始数据(不传则不挂载点击事件)。
   *
   * G2 的 `element:click` 给的 `event.data.data` **可能是数组**（线/面积等整条 mark 对应多个 datum，
   * G2 官方 elementSelect 也是 `data.data.slice(0, 1)` 这样用）。这里原样透传、类型放宽，
   * 由消费方按「行数组」归一 —— 按单条对象取字段会把数组读成 `0=[object Object]`（历史缺陷）。
   */
  onDrill?: (datum: Record<string, any> | Record<string, any>[]) => void;
  /**
   * 图表入场动画（由 lib/motion 的 g2Animate 算出，调用方不得自己拼）：
   * - `undefined` = **不往 spec 写 animate 键**，与改造前逐字节相同（默认预设 mp_default 的口径，
   *   用例 components/__tests__/DashboardChartSpec.test.ts 钉住）；
   * - `false` = 关掉 G2 动画；
   * - 对象 = `{ enter: { type, duration, easing } }`（type 取 @antv/g2 注册表名）。
   */
  motionAnimate?: Record<string, any> | false;
  /** 嵌入形态隐藏卡片内右上/悬浮刷新按钮（保留 chartId 供分页与首屏补齐逻辑使用） */
  hideRefreshButton?: boolean;
  /** B1 展示层映射（后端非默认语言随看板下发）：只改显示标签，不改原始数据与下钻参数 */
  labelMap?: ChartLabelMap | Record<string, any> | string | null;
}

// Map data URLs
const MAP_URLS = {
  china: 'https://assets.antv.antgroup.com/g2/china-topo.json',
  world: 'https://assets.antv.antgroup.com/g2/world-topo.json',
};

// Color palettes
// 主题令牌读取与系列色板已抽取至 lib/chartTheme(与 AnimatedTimeChart 共用单一真值源)


// Helper: check if data has group column for multi-series
export function detectGroupColumn(columns: string[], rows: any[], config: Record<string, any>): string | null {
  // 显式传空串 = 用户明确选择「不分组」，不得再自动探测把别的字符串列拉成分组；未传该键才自动探测
  if (config && config.groupCol !== undefined && config.groupCol !== null) {
    const s = String(config.groupCol).trim();
    return s ? String(config.groupCol) : null;
  }

  const xCol = config?.xCol || columns.find(c => typeof rows[0]?.[c] === 'string') || columns[0];
  const yCol = config?.yCol || columns.find(c => typeof rows[0]?.[c] === 'number') || columns[1];

  const candidateCols = columns.filter(c => {
    if (c === xCol || c === yCol) return false;
    if (typeof rows[0]?.[c] !== 'string') return false;
    const uniqueVals = new Set(rows.map(r => r[c]));
    return uniqueVals.size > 1 && uniqueVals.size < rows.length;
  });

  return candidateCols[0] || null;
}

// Helper: parse time value to Date object
export function parseTime(value: any): Date | null {
  if (!value) return null;
  const str = String(value);
  if (/^\d{10}$/.test(str)) return new Date(Number(str) * 1000);
  if (/^\d{13}$/.test(str)) return new Date(Number(str));
  const date = new Date(str);
  return isNaN(date.getTime()) ? null : date;
}

/**
 * 时间桶的**周期终点**（左闭右开右端，如 '2026-11' → 12月1日 00:00）；识别不了返回 null。
 *
 * 用途：`big_number_trend` 的环比必须跳过「进行中」的末桶 —— 当月只过了半个月、
 * 今天只过了半天，拿半截桶对比完整桶必然算出假跳水（2026-11-28 实测 -78%，
 * 按天对齐实际 +7%；月初打开更会算出 -99%）。终点 > now 即该周期还没过完。
 *
 * 键格式与后端 `planner._TIME_GRAIN_FMT_*` 对齐；`grain`（图表 config.time_grain）
 * 只用于消除歧义：'2026-11' 既可能是 11 月（month）也可能是第 11 周（week，%x-%v），
 * 第二段 >12 时必为周、≤12 时由 grain 仲裁，未给 grain 按月（主流口径）。
 * 返回 null = 不是时间键（如 "Jan"）或形状未知 → 调用方维持旧行为，不猜。
 */
export function timeBucketEnd(key: unknown, grain?: string): Date | null {
  const s = String(key ?? '').trim();
  if (!s) return null;
  const g = String(grain || '').toLowerCase();
  let m: RegExpExecArray | null;
  if ((m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})/.exec(s)))
    return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6] + 1);          // second
  if ((m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})$/.exec(s)))
    return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5] + 1);                  // minute
  if ((m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2})$/.exec(s)))
    return new Date(+m[1], +m[2] - 1, +m[3], +m[4] + 1);                         // hour
  if ((m = /^(\d{4})-Q([1-4])$/.exec(s)))
    return new Date(+m[1], +m[2] * 3, 1);                                        // quarter
  if ((m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s))) {
    // day；ES 的 week 粒度回的是周起始日（10 位日期）→ 按 grain 延到下周一
    const d = new Date(+m[1], +m[2] - 1, +m[3]);
    d.setDate(d.getDate() + (g === 'week' ? 7 : 1));
    return d;
  }
  if ((m = /^(\d{4})$/.exec(s))) return new Date(+m[1] + 1, 0, 1);              // year
  if ((m = /^(\d{4})-(\d{1,2})$/.exec(s))) {
    const n = +m[2];
    if (g === 'week' || n > 12) {
      // ISO 年-周（%x-%v）：1月4日必在第 1 周，4 号所在周的周一 + (n-1) 周 = 第 n 周周一，+7 天即终点
      const jan4 = new Date(+m[1], 0, 4);
      return new Date(+m[1], 0, 4 - ((jan4.getDay() + 6) % 7) + n * 7);
    }
    return new Date(+m[1], n, 1);      // month：Date 月 0-based，n=11 → 次月 1 日
  }
  return null;
}

// Helper: aggregate time series data
export function aggregateTimeData(
  rows: any[], xCol: string, yCol: string, groupCol: string | null,
  aggMethod: string = 'auto', timeGranularity: string = 'auto'
) {
  const parsedRows = rows.map(r => ({
    ...r,
    _time: parseTime(r[xCol]),
    _value: Number(r[yCol]) || 0,
  })).filter(r => r._time !== null);

  parsedRows.sort((a, b) => a._time!.getTime() - b._time!.getTime());

  let granularity = timeGranularity;
  if (granularity === 'auto' && parsedRows.length >= 2) {
    const first = parsedRows[0]._time!;
    const last = parsedRows[parsedRows.length - 1]._time!;
    const diffMs = last.getTime() - first.getTime();
    const diffDays = diffMs / (1000 * 60 * 60 * 24);

    if (diffDays <= 2) granularity = 'hour';
    else if (diffDays <= 90) granularity = 'day';
    else if (diffDays <= 730) granularity = 'week';
    else if (diffDays <= 1825) granularity = 'month';
    else granularity = 'year';
  }

  const formatTime = (date: Date): string => {
    switch (granularity) {
      case 'hour':
        return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')} ${String(date.getHours()).padStart(2, '0')}:00`;
      case 'day':
        return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
      case 'week': {
        const startOfWeek = new Date(date);
        startOfWeek.setDate(date.getDate() - date.getDay());
        return `${startOfWeek.getFullYear()}-W${String(Math.ceil((startOfWeek.getDate()) / 7)).padStart(2, '0')}`;
      }
      case 'month':
        return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}`;
      case 'year':
        return `${date.getFullYear()}`;
      default:
        return date.toISOString().slice(0, 10);
    }
  };

  const aggFunc = (values: number[], method: string): number => {
    switch (method) {
      case 'sum': return values.reduce((a, b) => a + b, 0);
      case 'avg': return values.reduce((a, b) => a + b, 0) / values.length;
      case 'max': return Math.max(...values);
      case 'min': return Math.min(...values);
      case 'count': return values.length;
      default: return values.reduce((a, b) => a + b, 0);
    }
  };

  if (groupCol) {
    const groups: Record<string, Record<string, number[]>> = {};
    parsedRows.forEach(r => {
      const timeKey = formatTime(r._time!);
      const groupVal = String(r[groupCol!]);
      if (!groups[groupVal]) groups[groupVal] = {};
      if (!groups[groupVal][timeKey]) groups[groupVal][timeKey] = [];
      groups[groupVal][timeKey].push(r._value);
    });

    const allTimeKeysSet: Record<string, boolean> = {};
    parsedRows.forEach(r => { allTimeKeysSet[formatTime(r._time!)] = true; });
    const allTimeKeys = Object.keys(allTimeKeysSet).sort();
    const seriesData: Record<string, (number | null)[]> = {};
    Object.entries(groups).forEach(([name, timeMap]) => {
      seriesData[name] = allTimeKeys.map(key => {
        const vals = timeMap[key];
        return vals ? aggFunc(vals, aggMethod) : null;
      });
    });

    return { xData: allTimeKeys, seriesData };
  } else {
    const timeMap: Record<string, number[]> = {};
    parsedRows.forEach(r => {
      const timeKey = formatTime(r._time!);
      if (!timeMap[timeKey]) timeMap[timeKey] = [];
      timeMap[timeKey].push(r._value);
    });

    const xData = Object.keys(timeMap).sort();
    const yData = xData.map(key => aggFunc(timeMap[key], aggMethod));
    return { xData, yData };
  }
}

// Helper: group data by a column
export function groupDataByColumn(rows: any[], xCol: string, yCol: string, groupCol: string) {
  const xSet: Record<string, boolean> = {};
  const groups: Record<string, Record<string, number>> = {};

  rows.forEach(r => {
    const xVal = String(r[xCol]);
    const groupVal = String(r[groupCol]);
    const yVal = Number(r[yCol]) || 0;

    xSet[xVal] = true;
    if (!groups[groupVal]) groups[groupVal] = {};
    groups[groupVal][xVal] = yVal;
  });

  let xData = Object.keys(xSet);
  const isTime = isTimeColumn(xData);

  if (isTime) {
    xData.sort((a, b) => {
      const da = parseTime(a);
      const db = parseTime(b);
      if (da && db) return da.getTime() - db.getTime();
      return a.localeCompare(b);
    });
  } else {
    xData.sort();
  }

  const seriesData: Record<string, (number | null)[]> = {};
  Object.entries(groups).forEach(([name, valMap]) => {
    seriesData[name] = xData.map(x => x in valMap ? valMap[x] : null);
  });

  return { xData, seriesData };
}

/**
 * 稀疏序列判定：线/面至少需要两个端点才画得出形状。
 * 只有一个数据点（或所有点 x 相同）时，整张图在 hover 之前什么都不显示 —— 用户看不到值。
 */
function isSparseSeries(data: any[], xCol: string): boolean {
  if (!Array.isArray(data) || data.length === 0) return false;
  return new Set(data.map(d => String(d?.[xCol] ?? ''))).size < 2;
}

/** 单点可见化用的实心圆点 mark：颜色随色盘，自身不出 tooltip（值仍由线/面 mark 的 shared tooltip 给） */
function visiblePointMark(encode: Record<string, any>) {
  return {
    type: 'point',
    encode: { x: encode.x, y: encode.y, color: encode.color, shape: 'circle' },
    style: { r: 4, fillOpacity: 1 },
    tooltip: false,
  };
}

/**
 * 线/面单 mark 在稀疏序列下包成 view 并叠加圆点，保证「不悬停也看得见这个点」。
 * 注：G2 v5 的 line mark 不认 v4 遗留写法 `point: { shapeSize }`（静默不渲染），必须走 mark 组合。
 */
function ensureVisiblePoints(spec: any, data: any[], xCol: string): any {
  if (!isSparseSeries(data, xCol)) return spec;
  const { type, encode, style, labels, ...view } = spec;
  return {
    ...view,
    type: 'view',
    children: [{ type, encode, style, labels }, visiblePointMark(encode)],
  };
}

/**
 * 给颜色附加 alpha（hex / rgb(a) / hsl(a) 皆可，其余原样返回）。
 * 输出不带空格：渐变串 `l(270) 0:<c1> 1:<c2>` 的色标正则虽能容忍空格，压成紧凑形式更稳。
 */
function withAlpha(color: string, alpha: number): string {
  const a = Math.round(Math.min(1, Math.max(0, alpha)) * 1000) / 1000;
  const c = (color || '').trim();
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(c);
  if (hex) {
    let h = hex[1];
    if (h.length === 3) h = h.split('').map(x => x + x).join('');
    const n = parseInt(h, 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
  }
  const fn = /^(rgba?|hsla?)\(([^)]*)\)$/i.exec(c);
  if (fn) {
    const parts = fn[2].split(/[,/\s]+/).filter(Boolean).slice(0, 3);
    if (parts.length === 3) return `${fn[1].toLowerCase()[0] === 'r' ? 'rgba' : 'hsla'}(${parts.join(',')},${a})`;
  }
  return c;
}

/**
 * 柱体竖向「同色系渐隐」（AS 风格 design-service 预设：顶部 rgba(brand,.6) → 底部 rgba(brand,.1)）。
 * `barFade=true` 取该口径；传数值则作为顶部 alpha（底部按其 1/6 收敛，保持同一形状）。
 * 与 `gradient`（跨色渐变）同时出现时 barFade 优先 —— 它描述的是同一系列的明暗纵深，不是第二系列。
 *
 * 角度取 `l(90)` 而非旧口径的 `l(270)`：@antv/g-lite 把 legacy 角 +90 换算为 CSS 角，
 * `l(270)` → 360deg = to top（色标 0 在底部），实测会把渐隐画成下深上浅、与素材相反；
 * `l(90)` → 180deg = to bottom，色标 0（深）才落在柱顶。gradient 保持 `l(270)` 不动：
 * 那是存量主题（科技风等）已验收的方向，改它等于顺带换别人的衣。
 */
/**
 * 系列色映射：G2 的分类色标按**数据里首次出现顺序**建域，这里必须同口径。
 *
 * 历史缺陷：柱体 `style.fill` 是个常量通道（一律取 colors[0]），会把色标按系列上色盖掉
 * → 图例是蓝/绿、柱子全是蓝，多系列根本分不出来（2026-11-10 反馈）。
 */
function seriesColorMap(data: any[], seriesField: string, colors: string[]): (value: unknown) => string {
  const domain: string[] = [];
  for (const row of data) {
    const key = String(row?.[seriesField] ?? '');
    if (!domain.includes(key)) domain.push(key);
  }
  // 本模块导入了 lucide 的 `Map` 图标，这里不能写 new Map()；null 原型避开 'constructor' 这类键碰撞
  const byValue: Record<string, string> = Object.create(null);
  domain.forEach((v, i) => { byValue[v] = colors[i % Math.max(1, colors.length)]; });
  return (value: unknown) => byValue[String(value ?? '')] || colors[0] || '#1677ff';
}

function barFadeFill(config: any, colors: string[]): string | undefined {
  const raw = config?.barFade;
  if (raw === undefined || raw === false || raw === '' || raw === 0) return undefined;
  const top = typeof raw === 'number' && Number.isFinite(raw) ? Math.min(1, Math.max(0.05, raw)) : 0.6;
  return `l(90) 0:${withAlpha(colors[0], top)} 1:${withAlpha(colors[0], Math.max(0.05, top / 6))}`;
}

/**
 * 面积填充口径（图表渲染与字模预览共用这一份数学）：竖向同色系渐隐 ——
 * 顶部按 `areaOpacity` 出实色，往下收敛到近透明（面积图的通行画法：填色是"纵深"，
 * 不是"色块"；平涂 0.5 的蓝会把整片糊成一块，线形反而读不出来）。
 *
 * `areaFade` 三态：未配 = 默认开；数值 = 开且作为顶部 alpha；false = 回到平涂。
 * 顶部沿用 `areaOpacity`，所以存量字模的这个旋钮继续生效（只是底端变透），没有废掉它。
 */
export function areaFadeStops(config: any): { top: number; bottom: number } | null {
  const raw = config?.areaFade;
  if (raw === false || raw === '') return null;
  const declared = Number(config?.areaOpacity);
  const fallback = Number.isFinite(declared) && config?.areaOpacity != null ? declared : 0.55;
  const top = typeof raw === 'number' && Number.isFinite(raw) ? raw : fallback;
  const clamped = Math.min(1, Math.max(0.05, top));
  // 底端按 1/6 收敛（与柱体渐隐同一形状），取两位小数免得色标串里拖一长串浮点尾数
  return { top: clamped, bottom: Math.round(Math.max(0.04, clamped / 6) * 100) / 100 };
}

/**
 * 面积 mark 的 style：默认渐隐，`areaFade=false` 时平涂。
 *
 * 多系列必须按**该系列自己的颜色**做纵深 —— 写死 colors[0] 会把系列洗成同色（与柱图同一历史缺陷）。
 * 走渐隐时不再写 fillOpacity：色标已带 alpha，再乘一道会把整片洗淡（同一件事只留一处口径）。
 */
function areaFillStyle(config: any, colors: string[], data?: any[], seriesField?: string | null,
  fallbackOpacity = 0.3): Record<string, any> {
  const fade = areaFadeStops(config);
  if (!fade) return { fillOpacity: Number(config?.areaOpacity ?? fallbackOpacity) };
  const fillOf = (c: string) => `l(90) 0:${withAlpha(c, fade.top)} 1:${withAlpha(c, fade.bottom)}`;
  if (seriesField && data?.length) {
    const colorOf = seriesColorMap(data, seriesField, colors);
    return { fill: (d: any) => fillOf(colorOf(d?.[seriesField])) };
  }
  return { fill: fillOf(colors[0]) };
}

/**
 * 柱体样式单一口径：圆角 + 填充（渐隐 > 渐变 > 色板主色）。bar/时序柱/瀑布/默认柱图共用。
 *
 * 传了 `seriesField` 时**填充必须按系列取色**（否则多系列柱子同色，图例白给）：
 * 渐隐/渐变都在“该系列自己的颜色”上做纵深，既保住 AS 观感，又让系列之间一眼分得开；
 * 没配渐隐/渐变时不写 fill，交回 G2 色标上色。
 */
function barBodyStyle(config: any, colors: string[], data?: any[], seriesField?: string | null): Record<string, any> {
  const radius = Number.parseFloat(config?.borderRadius ?? 4) || 0;
  const style: Record<string, any> = { radiusTopLeft: radius, radiusTopRight: radius };
  if (!seriesField || !data?.length) {
    const fill = barFadeFill(config, colors)
      || (config?.gradient ? `l(270) 0:${colors[0]} 1:${colors[1] || colors[0]}` : undefined);
    if (fill) style.fill = fill;
    return style;
  }
  const colorOf = seriesColorMap(data, seriesField, colors);
  const raw = config?.barFade;
  const fade = raw === undefined || raw === false || raw === '' || raw === 0
    ? undefined
    : (typeof raw === 'number' && Number.isFinite(raw) ? Math.min(1, Math.max(0.05, raw)) : 0.6);
  if (fade !== undefined) {
    style.fill = (d: any) => {
      const c = colorOf(d?.[seriesField]);
      return `l(90) 0:${withAlpha(c, fade)} 1:${withAlpha(c, Math.max(0.05, fade / 6))}`;
    };
  } else if (config?.gradient) {
    // 多系列的“渐变”是同色系纵深，不跟下一个系列借色（借了就把系列色洗掉了）
    style.fill = (d: any) => {
      const c = colorOf(d?.[seriesField]);
      return `l(270) 0:${c} 1:${withAlpha(c, 0.55)}`;
    };
  }
  return style;
}

/**
 * AS 风格「柱顶帽」(素材 bar.cap：有值柱顶 4px 压边、零值柱 1px 细线)。
 * G2 没有「只描顶边」的 interval 形状，改用同 x 带的浮动区间柱复刻：
 * 主柱与帽子共用 band 刻度 ⇒ 宽度与 x 位置天然对齐，无需换算柱宽。
 * 帽厚按绘图高反推为数据单位（轴域按数据极值估，G2 nice-tick 只会让帽子略细，不会消失）。
 * 分组柱图不画帽：主柱走 dodge 位移，第二个 mark 拿不到同一位移会错位（此时宁缺勿错）。
 */
function withBarCap(spec: any, config: any, data: any[], xCol: string, yCol: string, plotHeight: number): any {
  const capColor = typeof config?.barCap === 'string' && config.barCap.trim() ? config.barCap.trim() : undefined;
  if (!capColor || spec.encode?.color || data.length === 0) return spec;
  const values = data.map(d => Number(d[yCol]) || 0);
  const span = Math.max(...values) - Math.min(0, ...values) || 1;
  const half = (px: number) => (px / Math.max(40, plotHeight)) * span / 2;
  const capData = data.map(d => {
    const v = Number(d[yCol]) || 0;
    // 有值：帽跨柱顶居中；零值：底线以上 1px 细线（与素材 renderItem 的口径一致）
    return { ...d, __capLo: v === 0 ? 0 : v - half(4), __capHi: v === 0 ? half(1) * 2 : v + half(4) };
  });
  const { type, encode, style, labels, scale, interaction, ...view } = spec;
  return {
    ...view,
    type: 'view',
    children: [
      { type, encode, style, labels, scale, interaction },
      { type: 'interval', data: capData, encode: { x: xCol, y: ['__capLo', '__capHi'] }, style: { fill: capColor }, tooltip: false },
    ],
  };
}


/**
 * 无 canvas 度量时的文本占宽估算：全角字形（中日韩文字/全角标点）按 1em，其余按 0.6em。
 * 只用于「会不会挤在一起」的判定，宁可高估（多转一档/多截几个字）也不低估（糊成一坨）。
 */
const FULLWIDTH_CHAR = /[\u2E80-\u303F\u3040-\u33FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFE30-\uFE4F\uFF00-\uFF60\uFFE0-\uFFE6]/;

export function estimateTextWidth(text: string, fontSize: number): number {
  let w = 0;
  for (const ch of String(text)) w += FULLWIDTH_CHAR.test(ch) ? fontSize : fontSize * 0.6;
  return w;
}

/** 按估算宽度截断（尾部省略号）。截断而非抽稀：一个类目都不丢，完整值仍可 hover 看 tooltip。 */
export function truncateToWidth(text: string, maxWidth: number, fontSize: number): string {
  if (!Number.isFinite(maxWidth) || maxWidth <= 0) return text;
  if (estimateTextWidth(text, fontSize) <= maxWidth) return text;
  const budget = Math.max(0, maxWidth - fontSize * 0.6);
  let w = 0;
  let out = '';
  for (const ch of String(text)) {
    const cw = FULLWIDTH_CHAR.test(ch) ? fontSize : fontSize * 0.6;
    if (w + cw > budget) break;
    w += cw;
    out += ch;
  }
  return `${out}…`;
}

const XAXIS_ROTATE_STEPS = [0, 30, 45, 60, 90];
const XAXIS_SIDE_PADDING = 24;         // baseSpec 的左右留白（与 padding[1]/[3] 同源）
const XAXIS_BASE_PADDING = 40;          // 未旋转时的底部留白（维持历史版式）
const XAXIS_MAX_PADDING_RATIO = 0.28;   // 轴下方最多吃掉图高 28%，再多就挤压绘图区
const XAXIS_MAX_PADDING = 96;

/**
 * X 轴类目标签排布裁决：数据多 / 标签长时自动选旋转角、撑高轴带、按需截断。
 *
 * 为什么不能交给 G2 自动旋转（历史缺陷根因）：`labelAutoRotate` 的碰撞消解会把标签转进
 * 「轴带」，而轴带高度 = 组件 size —— 显式 padding 下 `computeAxisSize` 根本不被调用
 * （runtime/layout.js 的 `autoSizeOf` 只在 `padding === 'auto'` 分支里算尺寸），size 恒为
 * 默认 45px。200px 的长标签转 45° 需要 ~150px 竖向空间，contain 检测在任何角度都过不了，
 * autoRotate 的 `recoverWhenFailed` 于是把角度复位成 0 —— 标签原地水平挤成一坨（Chat 结果图）。
 * 结论：角度自己定，并把 padding[2] 与轴 `size` 一起撑开，让「旋转后的投影」真有地方放。
 *
 * 档位择优：旋转是用「竖向空间」换「横向可容纳宽度」，只有换得更多才值得转 ——
 * 类目很少但单个标签很长时（band 很宽），水平截断比旋转保字更多，就不转。
 * 两个方向都得夹住：竖向 = 斜投影装得进轴带；横向 = 最外侧那条标签不能溢出画布
 * （θ>0 时 G2 按 start 对齐从 tick 单向伸出，θ=0 时居中向两侧各占一半）。
 */
export function resolveXAxisLabelLayout(
  labels: string[],
  opts: { width: number; height: number; fontSize: number; explicitRotate?: number },
): { rotate: number; bottomPadding: number; maxLabelWidth: number; truncate: boolean; hideWhenOverlap: boolean } {
  const { width, height, fontSize, explicitRotate = 0 } = opts;
  const sin = (deg: number) => Math.sin((deg * Math.PI) / 180);
  const lineH = fontSize * 1.25 + 8;                     // 标签行高 + tick/labelSpacing
  const plotWidth = Math.max(60, width - XAXIS_SIDE_PADDING * 2);  // 扣左右 padding
  const maxRoom = Math.max(XAXIS_BASE_PADDING, Math.min(XAXIS_MAX_PADDING, Math.round(height * XAXIS_MAX_PADDING_RATIO)));
  const room = Math.max(fontSize * 2, maxRoom - lineH);  // 可用于标签斜向投影的高度
  const base = { rotate: explicitRotate, bottomPadding: XAXIS_BASE_PADDING, maxLabelWidth: 0, truncate: false, hideWhenOverlap: false };
  if (labels.length === 0) return base;
  const band = plotWidth / labels.length;
  const wMax = labels.reduce((m, t) => Math.max(m, estimateTextWidth(t, fontSize)), 0);
  const fits = labels.length < 2 || wMax + 6 <= band;
  const keep = (deg: number) => {
    const cos = Math.cos((deg * Math.PI) / 180);
    // 最外侧 tick 到画布边缘还有 sidePad + band/2，超出就会被裁（G2 不做沿轴方向的兼容）
    const lateral = deg === 0 ? (XAXIS_SIDE_PADDING + band / 2) * 2 : (XAXIS_SIDE_PADDING + band / 2) / cos;
    return deg === 0
      ? Math.min(wMax, band - 6, lateral)
      : Math.min(wMax, room / sin(deg), lateral);
  };
  // 相邻斜标签的垂直间距 = band·sinθ，必须放得下一行文字，否则该档位仍然糊
  const allowed = (deg: number) => deg === 0 || band * sin(deg) >= lineH * 1.05;
  const rotate = explicitRotate || (fits ? 0
    : XAXIS_ROTATE_STEPS.filter(allowed).reduce((best, deg) => (keep(deg) > keep(best) ? deg : best), 0));
  const maxLabelWidth = Math.max(fontSize * 3, rotate === 0 ? (fits ? wMax : keep(0)) : keep(rotate));
  return {
    rotate,
    bottomPadding: Math.max(XAXIS_BASE_PADDING, Math.min(maxRoom, Math.ceil(maxLabelWidth * sin(rotate) + lineH))),
    maxLabelWidth,
    truncate: maxLabelWidth < wMax - 1,
    // 极端拥挤（连竖排都放不下）才允许 G2 抽稀，其余情况一律全量呈现 + 截断
    hideWhenOverlap: band < lineH,
  };
}

// ── Y 轴刻度排布（数字压缩 + 左侧留白）──────────────────────────────────────

const YAXIS_BASE_PADDING = XAXIS_SIDE_PADDING;  // baseSpec 的左留白（与 padding[3] 同源）
const YAXIS_MAX_PADDING_RATIO = 0.32;           // 左侧最多吃掉图宽 32%，再多就挤压绘图区
const YAXIS_MAX_PADDING = 150;
const YAXIS_LABEL_GAP = 14;                     // tick 4 + labelSpacing 4 + 余量

/** 真的画「数值 y 轴」的图型：饼/玫瑰/漏斗/词云/地图等没有 y 刻度，左侧留白不动。 */
const Y_NUMBER_AXIS_TYPES = new Set([
  'bar', 'line', 'area', 'scatter',
  'timeseries_line', 'timeseries_bar', 'timeseries_area', 'waterfall',
]);

const compactNumberFormatters: Record<string, Intl.NumberFormat> = {};

/**
 * Y 轴刻度数字压缩：大数按语言习惯折成「万/亿」（en 为 K/M/B）后再排版。
 *
 * 为什么必须压缩 + 自己核算留白（历史缺陷根因）：左侧留白固定 24px，而 8 位数标签宽约 55px
 * —— 标签从轴边向左伸出画布后被整条裁掉，只剩末位一两格贴轴叠成一列；用户看到的是
 * 「Y 轴数字重叠」，实际是每条标签的残尾。压缩与留白必须同源（见 resolveYAxisLabelLayout），
 * 只做其中一半仍会被裁。
 */
export function formatAxisNumber(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value ?? '');
  // 小数字原样：compact 会把 999.6 折成「1K」、0.5 折成「0」——错数比长标签危害大
  if (Math.abs(n) < 1000) return String(n);
  const locale = String(i18n.language || '').toLowerCase().startsWith('en') ? 'en-US' : 'zh-CN';
  const formatter = compactNumberFormatters[locale]
    || (compactNumberFormatters[locale] = new Intl.NumberFormat(locale, { notation: 'compact', maximumFractionDigits: 1 }));
  return formatter.format(n);
}

/**
 * Y 轴左侧留白裁决：取轴域端点（含 0）压缩后的最宽标签回推 padding[3]。
 *
 * 与 x 轴同理不能交给 G2 自己算（显式 padding 下 autoSizeOf 不参与，轴组件 size 恒为默认值），
 * 又不能无限给（超长标签会把绘图区挤没），故夹到图宽的 32%。
 */
export function resolveYAxisLabelLayout(
  values: unknown[],
  opts: { width: number; fontSize: number },
): { leftPadding: number } {
  const { width, fontSize } = opts;
  let lo = 0;
  let hi = 0;
  for (const v of values) {
    const n = Number(v);
    if (!Number.isFinite(n)) continue;
    if (n < lo) lo = n;
    if (n > hi) hi = n;
  }
  const widest = Math.max(
    estimateTextWidth(formatAxisNumber(lo), fontSize),
    estimateTextWidth(formatAxisNumber(hi), fontSize),
  );
  const maxRoom = Math.max(YAXIS_BASE_PADDING, Math.min(YAXIS_MAX_PADDING, Math.round(width * YAXIS_MAX_PADDING_RATIO)));
  return { leftPadding: Math.max(YAXIS_BASE_PADDING, Math.min(maxRoom, Math.ceil(widest) + YAXIS_LABEL_GAP)) };
}

/** 不参与 X 轴类目标签自动排布：无极坐标轴（饼/玫瑰/仪表/漏斗/地图/词云/HTML 渲染），
 *  或 x 轴沿圆周排布（radar/radial_bar，统一旋转角无意义）。 */
const NO_X_LABEL_LAYOUT_TYPES = new Set([
  'pie', 'rose', 'gauge', 'funnel', 'word_cloud', 'tree', 'treemap', 'sankey',
  'text_display', 'big_number_trend', 'table_value', 'china_map', 'world_map',
  'radar', 'radial_bar', 'widget_decision', 'donut', 'progress_rank',
]);

/** 饼图外围标签单条最大宽度：超出截断（完整名仍在 tooltip/图例里）。
 *  spider 列贴在画布两侧，列位 = 外半径 + 引导线长，不限制宽长名字会把列推出画布。 */
const PIE_LABEL_MAX_WIDTH = 80;

const LEGEND_BAND_MARKER = 14;   // 色块(8) + 色块与文字间距
const LEGEND_BAND_ITEM_GAP = 12; // 主题 colPadding
const LEGEND_BAND_SLACK = 10;    // 上下留白：贴边看着就像被裁
const LEGEND_CROSS_PADDING = 12; // legendCategory 的 defaultCrossPadding：轴带里图例与绘图区的间隙

/**
 * 横排图例（top/bottom）的轴带高度裁决。
 *
 * 图例住在 padding 轴带里：带子高度不够时，多出来的行会被画到画布外（用户反馈
 * 「左下角图例被挡住 / 只剩一条」）。按条目标签估宽分行，再回推轴带高度；
 * 调用方必须把同一个值同时写进 `padding` 与图例 `size`，否则 G2 仍按默认 40px 排版。
 */
export function resolveLegendBandHeight(
  labels: string[],
  opts: { width: number; fontSize: number },
): number {
  const { width, fontSize } = opts;
  const usable = Math.max(160, width - XAXIS_SIDE_PADDING * 2);
  const rowHeight = Math.round(fontSize * 1.8);
  let rows = 1;
  let lineWidth = 0;
  for (const label of labels) {
    const w = estimateTextWidth(String(label), fontSize) + LEGEND_BAND_MARKER + LEGEND_BAND_ITEM_GAP;
    if (lineWidth > 0 && lineWidth + w > usable) {
      rows += 1;
      lineWidth = w;
    } else {
      lineWidth += w;
    }
  }
  return rows * rowHeight + LEGEND_BAND_SLACK;
}

// ── KPI 大数字版式（text_display / big_number_trend 共用）─────────────────────
const KPI_PADDING_X = 16;
const KPI_MIN_VALUE_FONT = 12;
const KPI_MIN_DELTA_FONT = 9;

/** KPI 上下留白：这两类图不渲染坐标轴，沿用 baseSpec 的 40px 轴留白等于凭空吃掉 80px 绘图区，
 *  小尺寸卡片连「数值 + 涨幅」两行都装不下 —— 按图高收敛到 6~16px。 */
export const kpiPaddingY = (height: number) => Math.max(6, Math.min(16, Math.round(height * 0.1)));

/**
 * 大数字 + 涨幅的排版裁决：以**绘图区**为坐标系，字号与行位随图表实际尺寸收敛。
 *
 * 为什么必须自己算（2026-11-12 反馈「大数字下面的涨幅看不到了」根因）：G2 把 mark 层
 * `translate(paddingLeft, paddingTop)` 到了绘图区原点（runtime/plot.js updateBBox），所以
 * `style.x/y` 是**绘图区**坐标。旧写法 `height / 2 ± 20` 拿整图高当基准又用固定偏移，涨幅行的
 * 画布 y = paddingTop + height/2 + 20，图高 ≤130 时越过画布下沿被裁掉半行；x 同理整体右偏 paddingLeft。
 *
 * 两条约束同时成立（缺一不算「适配」）：
 * ① 纵向 —— 数值行 + 行距 + 涨幅行整体在绘图区垂直居中，装不下先缩数值字号（涨幅字号有下限，
 *    它已是最小可读单位，再缩等于没有）；
 * ② 横向 —— 两行各自按 estimateTextWidth 夹进绘图区宽（长数字、带「同比 | 环比」前缀同样可见）。
 *
 * 返回的 padding 与坐标是同一口径，调用方把 padding 原样写进 spec 即可（不得两处各算一遍留白）。
 */
export function kpiNumberLayout(opts: {
  width: number; height: number;
  valueText: string; deltaText?: string;
  /** 数值行基准字号（用户配置优先）：作为上限，仍会被可用高/宽夹小 */
  baseValueFontSize?: number;
}): {
  padding: [number, number, number, number];
  cx: number;
  value: { y: number; fontSize: number };
  delta: { y: number; fontSize: number } | null;
} {
  const { width, height, valueText, deltaText = '' } = opts;
  const base = Number(opts.baseValueFontSize);
  const padY = kpiPaddingY(height);
  const innerWidth = Math.max(24, width - KPI_PADDING_X * 2);
  const innerHeight = Math.max(24, height - padY * 2);
  const hasDelta = !!deltaText;
  // 涨幅行：占绘图区高 16%，夹在 9~14px。不跟数值等比缩是因为它字号本就小，
  // 等比下去会跌破可读下限（缩没 = 静默丢信息，等同把涨幅藏回画布外）。
  const deltaFontSize = hasDelta ? Math.max(KPI_MIN_DELTA_FONT, Math.min(14, Math.round(innerHeight * 0.16))) : 0;
  const gap = hasDelta ? Math.max(3, Math.min(8, Math.round(innerHeight * 0.06))) : 0;
  // 按宽回缩：给定字号下估宽超了，就按比例换算出「刚好塞进 innerWidth」的字号（不低于下限）
  const fitByWidth = (text: string, size: number, minSize: number) => {
    const w = estimateTextWidth(text, size);
    return w <= innerWidth ? size : Math.max(minSize, Math.floor(innerWidth * size / w));
  };
  const valueRoom = hasDelta ? innerHeight - deltaFontSize - gap : innerHeight;
  // 取整后才参与排版：否则「渲染字号（整数）」与「占位高度（小数）」不一致，行数会整块偏移半像素
  const valueFontSize = Math.round(fitByWidth(String(valueText),
    Math.max(KPI_MIN_VALUE_FONT, Math.min(Number.isFinite(base) && base > 0 ? base : 36, valueRoom)),
    KPI_MIN_VALUE_FONT));
  const deltaSize = hasDelta ? fitByWidth(deltaText, deltaFontSize, KPI_MIN_DELTA_FONT) : 0;
  const total = valueFontSize + (hasDelta ? gap + deltaSize : 0);
  const top = (innerHeight - total) / 2;
  return {
    padding: [padY, KPI_PADDING_X, padY, KPI_PADDING_X],
    cx: innerWidth / 2,
    value: { y: top + valueFontSize / 2, fontSize: valueFontSize },
    delta: hasDelta ? { y: top + valueFontSize + gap + deltaSize / 2, fontSize: deltaSize } : null,
  };
}

// ── 数值列识别不到就显式失败（不把 undefined 塞进 encode）──────────────────────
// G2 拿到 `encode: { x: undefined, y: undefined }` 只抛英文
// "Missing encode for x or y channel."，用户读不出是数据问题还是图型问题；更糟的是
// `Number(r[undefined]) || 0` 这类写法 —— 图「画出来了」但全是 0（静默错数）。
// 这里按与各分支同一口径（首行取值类型）先判一次，识别不到就抛中文可行动原因
// （`reasonOf` 取 Error.message，渲染失败卡片原样显示）。
// 例外：table_value 走 HTML 表格、widget_* 是控件、sankey 自带更具体的「源/目标/数值」校验。
const NO_VALUE_COLUMN_TYPES = new Set(['table_value', 'sankey']);

function isNumericText(v: unknown): boolean {
  if (typeof v !== 'string' || !v.trim()) return false;
  return Number.isFinite(Number(v));
}

function assertValueColumn(chartType: string, columns: string[], rows: any[], config: Record<string, any>): void {
  if (!columns?.length || !rows?.length) return;                 // 空数据由外层空态处理
  if (NO_VALUE_COLUMN_TYPES.has(chartType) || chartType.startsWith('widget_')) return;
  const head = rows[0] ?? {};
  if (columns.some(c => typeof head[c] === 'number')) return;    // 有数字列 → 交给各分支自己取
  // 用户显式绑了数值列（且该列真实存在）：尊重显式选择，不替人改口径
  const explicit = ['yCol', 'valCol', 'valueCol', 'dataCol']
    .map(k => k === 'yCol' ? (config?.kpi?.valueField || config?.[k]) : config?.[k])
    .find(c => typeof c === 'string' && columns.includes(c as string));
  if (explicit) return;
  const typeName = CHART_TYPES.find(c => c.value === chartType)?.label || chartType;
  const quoted = columns.filter(c => isNumericText(head[c]));
  if (quoted.length) {
    throw new Error(`数值列被写成了字符串：${quoted.slice(0, 4).join('、')}。`
      + '图表按取值类型识别数值列，字符串形态会被当成维度列 —— '
      + '请让取数返回数字（不要带引号/千分位），或重新刷新该图让缓存按新口径重算。');
  }
  throw new Error(`图型「${typeName}」需要一列数值，但当前结果里没有数字列`
    + `（列：${columns.slice(0, 6).join('、') || '无'}）。请检查该图的取数口径，或改用表值图/文本展示。`);
}

// ── 数值列类型归一（字符串数字 → number）+ 归一事实回传 ────────────────────
// 服务端已收口归一（`normalize_chart_rows`：Decimal→float），但存量 `data_cache`、旧后端进程、
// 以及不经数据集入口的通道仍可能下发字符串形态的数字（线上实测 `"0.0080"`）。列角色推断只看
// `typeof === 'number'`，认不出就把图判成「没有数值列」—— 用户看到的是渲染失败。
// 这里把「整列都是严格数字字面量」的列按数值归一，并**把归一事实回传给渲染面显式提示**
// （no-silent-degradation §2：可诊断 + 行为可区分，不做静默兜底）。
// 两条硬边界：
// 1. 只在「一个 number 列都没有」时启用 —— 形态正常的数据零变化，影响面收到最小；
// 2. 只认严格数字字面量（不容忍千分位/百分号/货币符号）—— 把 "1,234" 当 1234 是编数字。
const STRICT_NUMERIC_RE = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/;

export function coerceNumericColumns(
  columns: string[], rows: any[],
): { rows: any[]; coerced: string[] } {
  const list = Array.isArray(rows) ? rows : [];
  const cols = Array.isArray(columns) ? columns : [];
  if (!cols.length || !list.length) return { rows: list, coerced: [] };
  // 已有数字列 → 形态正常，不碰（避免把本该是维度的数字串改掉口径）
  if (cols.some(c => typeof list[0]?.[c] === 'number')) return { rows: list, coerced: [] };
  const targets: string[] = [];
  for (const col of cols) {
    let ok = true, seen = false;
    for (const row of list) {
      // 数组行（```chart 块归一前形态）按列名寻址不了，保守不动
      if (!row || typeof row !== 'object' || Array.isArray(row)) { ok = false; break; }
      const v = row[col];
      if (v === null || v === undefined || v === '') continue;
      if (typeof v === 'number') { seen = true; continue; }
      if (typeof v === 'string' && STRICT_NUMERIC_RE.test(v.trim())) { seen = true; continue; }
      ok = false; break;
    }
    if (ok && seen) targets.push(col);
  }
  if (!targets.length) return { rows: list, coerced: [] };
  const next = list.map((row: any) => {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return row;
    const copy = { ...row };
    for (const col of targets) {
      const v = copy[col];
      if (v === null || v === undefined || v === '') continue;
      copy[col] = typeof v === 'number' ? v : Number(String(v).trim());
    }
    return copy;
  });
  return { rows: next, coerced: targets };
}

// Build G2 spec based on chart type
export interface ComboSeriesItem {
  key: string;
  name: string;
  field: string;
  kind: 'bar' | 'line' | 'area';
  color: string;
  right: boolean;
  data: Array<{ __x: string; __y: number; __s: string }>;
}

/**
 * 柱线组合系列归一（显式 series / seriesField 长表 / 宽表数值列三种声明方式）：
 * - 显式 `config.series` 优先（每项 `{ key, name, field, kind, color, right }`，right=true 走右轴独立刻度）；
 * - `config.seriesField` 长表按系列列分组（key = 分组值，值列取 `field || yCol || valCol`）；
 * - 都未配时退化为宽表：除 xCol 外所有数值列各成一个系列。
 * 同一 x 多行按数值求和，并按 xDomain 首现顺序对齐（缺类目补 0，不打乱时间轴）。
 */
export function comboSeriesSpec(
  config: Record<string, any>,
  columns: string[],
  rows: any[],
  palette: string[],
): { xDomain: string[]; series: ComboSeriesItem[] } {
  const list = Array.isArray(rows) ? rows : [];
  const xCol = config?.xCol || columns.find(c => list.some(r => typeof r?.[c] === 'string')) || columns[0] || '';
  const seenX = new Set<string>();
  const xDomain: string[] = [];
  for (const r of list) {
    const x = String(r?.[xCol] ?? '');
    if (!seenX.has(x)) { seenX.add(x); xDomain.push(x); }
  }
  const numCol = config?.yCol || config?.valCol || columns.find(c => list.some(r => typeof r?.[c] === 'number')) || '';
  const colorAt = (i: number) => (palette?.length ? palette[i % palette.length] : '#003ac5');
  const kindOf = (k: unknown, dflt: string): 'bar' | 'line' | 'area' =>
    k === 'bar' || k === 'line' || k === 'area' ? k : (dflt === 'line' || dflt === 'area' ? dflt : 'bar');

  type RawDef = { key: string; name?: string; field?: string; kind?: string; color?: string; right?: boolean };
  let defs: RawDef[] = [];
  let longField = '';
  if (Array.isArray(config?.series) && config.series.length) {
    defs = config.series
      .filter((s: any) => s && typeof s === 'object' && (s.key || s.field))
      .map((s: any) => ({ ...s, key: String(s.key || s.field) }));
    if (config?.seriesField || config?.groupCol) longField = String(config.seriesField || config.groupCol);
  } else if ((config?.seriesField || config?.groupCol) && columns.includes(config.seriesField || config.groupCol)) {
    longField = String(config.seriesField || config.groupCol);
    const groups: string[] = [];
    for (const r of list) {
      const g = String(r?.[longField] ?? '');
      if (g && !groups.includes(g)) groups.push(g);
    }
    defs = groups.map(g => ({ key: g, name: g, field: numCol, kind: config?.defaultKind }));
  } else {
    const valueCols = columns.filter(c => c !== xCol && list.some(r => typeof r?.[c] === 'number'));
    defs = valueCols.map(c => ({ key: c, name: c, field: c, kind: config?.defaultKind }));
  }

  const out: ComboSeriesItem[] = [];
  const pushDef = (d: RawDef, idx: number) => {
    const name = String(d.name || d.key);
    const field = String(d.field || numCol || d.key);
    const acc = new globalThis.Map<string, number>();
    for (const r of list) {
      if (longField && String(r?.[longField] ?? '') !== d.key) continue;
      const x = String(r?.[xCol] ?? '');
      const v = Number(r?.[field]);
      if (!Number.isFinite(v)) continue;
      acc.set(x, (acc.get(x) || 0) + v);
    }
    out.push({
      key: d.key,
      name,
      field,
      kind: kindOf(d.kind, String(config?.defaultKind || 'bar')),
      color: d.color || colorAt(idx),
      right: !!d.right,
      data: xDomain.map(x => ({ __x: x, __y: acc.get(x) ?? 0, __s: name })),
    });
  };
  defs.forEach(pushDef);

  // seriesField 长表：显式 series 未覆盖到的分组值追加在尾部，不静默丢数据
  if (longField) {
    const known = new Set(out.map(s => s.key));
    const extras: string[] = [];
    for (const r of list) {
      const g = String(r?.[longField] ?? '');
      if (g && !known.has(g) && !extras.includes(g)) extras.push(g);
    }
    extras.forEach(g => pushDef({ key: g, name: g, field: numCol, kind: config?.defaultKind }, out.length));
  }
  return { xDomain, series: out };
}

/** 圆环扇区 SVG path（外弧顺时针 + 内弧逆时针闭合；满圆留 1e-4 弧度缝隙避免起止重合不渲染） */
export function donutArcPath(cx: number, cy: number, rOuter: number, rInner: number, startAngle: number, endAngle: number): string {
  const span = endAngle - startAngle;
  if (!(span > 0)) return '';
  const end = span >= Math.PI * 2 - 1e-6 ? startAngle + Math.PI * 2 - 1e-4 : endAngle;
  const polar = (r: number, a: number) => `${(cx + r * Math.cos(a)).toFixed(3)} ${(cy + r * Math.sin(a)).toFixed(3)}`;
  const large = end - startAngle > Math.PI ? 1 : 0;
  return [
    `M ${polar(rOuter, startAngle)}`,
    `A ${rOuter} ${rOuter} 0 ${large} 1 ${polar(rOuter, end)}`,
    `L ${polar(rInner, end)}`,
    `A ${rInner} ${rInner} 0 ${large} 0 ${polar(rInner, startAngle)}`,
    'Z',
  ].join(' ');
}

export function buildG2Spec(chartType: string, columns: string[], rows: any[], config: Record<string, any>, isDark: boolean, width: number, height: number, visual?: LocalVisual) {
  isDark = visual?.mode ? visual.mode === 'dark' : isDark;
  // 图表配色运行时读取主题令牌(--chart-*/--foreground/--card),随 9 套主题联动;
  // isDark 仅用于 G2 内置 classic/classicDark 网格底纹与字重微调
  const colors = config?.colorScheme?.length ? config.colorScheme : visual?.palette?.length ? visual.palette : readChartPalette(isDark);
  const local = !!visual?.mode;
  const textColor = visual?.textColor || (local ? (isDark ? '#e2e8f0' : '#111827') : readToken('--foreground', isDark ? '#f0f0f0' : '#333'));
  const subTextColor = visual?.subTextColor || (local ? (isDark ? '#94a3b8' : '#6b7280') : readToken('--muted-foreground', isDark ? '#aaa' : '#555'));
  // 渐变卡片底时画布透明透出外层 CSS 渐变；tooltip 不能跟着变透明
  const bgColor = chartCanvasBackground(visual?.viewBg, local ? (isDark ? '#0f172a' : '#ffffff') : readToken('--card', isDark ? '#1f1f3a' : '#ffffff'));
  const surfaceBg = bgColor === 'transparent' ? (isDark ? '#0f172a' : '#ffffff') : bgColor;
  const borderColor = config?.axisStyle?.gridColor || config?.gridColor || visual?.gridColor || (local ? (isDark ? '#334155' : '#e5e7eb') : readToken('--border', isDark ? '#444' : '#e5e7eb'));
  const tooltipBg = visual?.popoverBg || (local ? surfaceBg : readToken('--popover', surfaceBg));
  const tooltipText = local ? textColor : readToken('--popover-foreground', textColor);
  // Axis label styling — brighter, larger, bolder on dark backgrounds
  // 字模轴字号: 素材 chartTypography.axisLabelSize / legendSize 均 12px, 主题包给了就按它走(未给维持原明暗自适应 11/12)
  const axisFontSize = Number.parseFloat(config?.axisLabelSize ?? '') || undefined;
  const axisLabelStyle = isDark
    ? { labelFill: textColor, labelFontSize: axisFontSize ?? 12, labelFontWeight: '600' as const }
    : { labelFill: subTextColor, labelFontSize: axisFontSize ?? 11, labelFontWeight: '400' as const };
  const legendLabelStyle = isDark
    ? { fill: textColor, fontSize: axisFontSize ?? 12, fontWeight: '600' as const }
    : { fill: subTextColor, fontSize: axisFontSize ?? 11 };

  // 坐标轴显式配置（图表级覆盖，在「坐标轴」页可配）：这一组曾经只写 config、无人消费，
  // 面板拉满也没反应（ui-vis-library-style.md §2：“存了不生效”就是缺陷，不是待办）。
  // 0 = 自动（由 resolveXAxisLabelLayout 按标签宽/类目数裁决），>0 = 用户指定的固定角度。
  const rotate = Math.max(0, Math.min(90, Number(config?.xAxisLabelRotate) || 0));
  const axisGrid = config?.showGrid === false ? { grid: false } : {};
  // X 向网格独立旋钮：只想要横向参考线时 xGrid=false，未配时沿用 showGrid
  const xAxisGrid = config?.showGrid === false || config?.xGrid === false ? { grid: false } : {};
  const axisChromeOff = config?.axisLine === false || config?.axisTick === false
    || (config?.axisLabelWeight !== undefined && config?.axisLabelWeight !== '');
  const styledAxisLabel = (base: Record<string, any>) => axisChromeOff
    ? {
        ...base,
        ...(config?.axisLine === false ? { lineStrokeOpacity: 0 } : {}),
        ...(config?.axisTick === false ? { tickOpacity: 0 } : {}),
        ...(config?.axisLabelWeight !== undefined && config?.axisLabelWeight !== '' ? { labelFontWeight: config.axisLabelWeight } : {}),
      }
    : base;
  // y 轴不渲染标题：G2 的 y 轴标题默认竖排（theme.axisLeft.titleDirection='vertical' + rotate(-90)），
  // 小字号旋转后贴左边缘糊成一排，用户读不出（反馈“左侧字看不清”），而原文又是物理列名；
  // 但用户显式写了「Y轴名称」时照他说的渲染（显式覆盖优先于默认）。
  const yAxis: any = config?.showYAxis === false ? false : {
    title: typeof config?.yAxisName === 'string' && config.yAxisName.trim() ? config.yAxisName.trim() : false,
    ...axisGrid,
    ...(config?.axisLine === false ? { line: false } : {}),
    ...(config?.axisTick === false ? { tick: false } : {}),
    style: styledAxisLabel(axisLabelStyle),
  };

  const xCol = config?.xCol || columns.find(c => typeof rows[0]?.[c] === 'string') || columns[0];
  const yCol = config?.yCol || columns.find(c => typeof rows[0]?.[c] === 'number') || columns[1];
  // 识别不到数值列 → 抛中文可行动原因（不把 undefined 交给 G2 换回英文报错）
  assertValueColumn(chartType, columns, rows, config);

  // Detect group column
  const groupCol = detectGroupColumn(columns, rows, config);
  const hasGroups = groupCol && ['line', 'bar', 'area'].includes(chartType);

  // Check if x-axis is time data
  const xValues = rows.map(r => r[xCol]);
  const isTimeData = isTimeColumn(xValues);

  // Time aggregation settings
  const enableTimeAgg = config?.enableTimeAgg === true;
  const timeGranularity = config?.timeGranularity || 'auto';
  const aggMethod = config?.aggMethod || 'sum';

  // Prepare data
  let processedData: any[] = [];
  let seriesField: string | null = null;
  // 多系列分组扁平化会跳过空点（某系列在某类目无数据），processedData 的类目首现顺序
  // 因此按「首个系列拥有的类目 → 后续系列补齐的类目」排列，G2 的 cat 轴拿首现顺序建域 →
  // 时间类目被打乱（历史缺陷：月度×分站折线，cn 缺的月份被后面站点追加到 2026-11 之后）。
  // 这里显式保留「全局排序后的完整类目序列」，在轴上钉死域顺序，与扁平化跳过空点互不干扰。
  let xDomain: string[] | null = null;

  if (enableTimeAgg && isTimeData) {
    const aggResult = aggregateTimeData(rows, xCol, yCol, groupCol, aggMethod, timeGranularity);
    if (groupCol && aggResult.seriesData) {
      // Multi-series with time aggregation
      seriesField = groupCol;
      xDomain = aggResult.xData;
      Object.entries(aggResult.seriesData).forEach(([name, values]) => {
        aggResult.xData.forEach((x, i) => {
          if (values[i] !== null) {
            processedData.push({ [xCol]: x, [yCol]: values[i], [groupCol]: name });
          }
        });
      });
    } else {
      // Single series with time aggregation
      xDomain = aggResult.xData;
      processedData = aggResult.xData.map((x, i) => ({
        [xCol]: x,
        [yCol]: aggResult.yData![i],
      }));
    }
  } else if (hasGroups) {
    // Multi-series without time aggregation
    seriesField = groupCol;
    const grouped = groupDataByColumn(rows, xCol, yCol, groupCol!);
    xDomain = grouped.xData;
    Object.entries(grouped.seriesData).forEach(([name, values]) => {
      grouped.xData.forEach((x, i) => {
        if (values[i] !== null) {
          processedData.push({ [xCol]: x, [yCol]: values[i], [groupCol!]: name });
        }
      });
    });
  } else {
    // Single series, sort by time if needed
    if (isTimeData) {
      const sortedRows = [...rows].sort((a, b) => {
        const da = parseTime(a[xCol]);
        const db = parseTime(b[xCol]);
        if (da && db) return da.getTime() - db.getTime();
        return 0;
      });
      processedData = sortedRows.map(r => ({ ...r }));
    } else {
      processedData = rows.map(r => ({ ...r }));
    }
  }

  // X 轴类目标签排布（自动旋转角 + 轴带撑高 + 按需截断）：依赖标签集，故在数据准备后裁决。
  // x 通道实际编码的列在分支间有差异（时序族走 timeCol、瀑布走 categoryCol、日历热力走 dateCol…），
  // 拿错列会按错的标签集判角；标签集也要取真正渲染的那批行（时间聚合后类目数会变）。
  const xLabelCol = chartType.startsWith('timeseries') ? (config?.timeCol || xCol)
    : chartType === 'waterfall' ? (config?.categoryCol || xCol)
    : chartType === 'calendar_heatmap' ? (config?.dateCol || xCol)
    : chartType === 'bubble' ? (config?.xCol || columns.find(c => typeof rows[0]?.[c] === 'number') || xCol)
    : xCol;
  const xLabelRows = chartType.startsWith('timeseries') ? rows : processedData;
  const xLabelFontSize = Number(axisLabelStyle.labelFontSize) || 11;
  const xLabels = NO_X_LABEL_LAYOUT_TYPES.has(chartType)
    ? []
    : [...new Set(xLabelRows.map(r => String(r[xLabelCol] ?? '')))];
  const xLayout = resolveXAxisLabelLayout(xLabels, {
    width, height, fontSize: xLabelFontSize, explicitRotate: rotate,
  });
  // Y 轴数字与左侧留白同源裁决（压缩后的最宽刻度回推 padding[3]），理由见 resolveYAxisLabelLayout。
  // 取值口径与各分支实际编码的 y 通道一致：时序族用 valCol，瀑布是累计值（逐行滚动求和）。
  const yValueCol = (chartType.startsWith('timeseries') || chartType === 'waterfall')
    ? (config?.valCol || yCol)
    : yCol;
  const ySourceRows = chartType.startsWith('timeseries') ? rows : processedData;
  const yNumberValues = (() => {
    if (!Y_NUMBER_AXIS_TYPES.has(chartType) || config?.showYAxis === false) return [];
    if (chartType === 'waterfall') {
      let acc = 0;
      return ySourceRows.map(d => { acc += Number(d?.[yValueCol]) || 0; return acc; });
    }
    return ySourceRows.map(d => d?.[yValueCol]);
  })();
  const yLayout = resolveYAxisLabelLayout(yNumberValues, {
    width, fontSize: Number(axisLabelStyle.labelFontSize) || 11,
  });
  // 刻度格式化必须与留白估算用同一个函数：否则「算宽度时压缩、实际渲染不压缩」标签仍会撑破轴带
  if (yAxis && yNumberValues.some(v => Number.isFinite(Number(v)))) {
    yAxis.labelFormatter = (v: any) => formatAxisNumber(v);
  }
  // 柱顶帽/瀑布等按绘图区高反推数据单位的分支共用：扣掉上下 padding 后的真实高度
  const plotHeightHint = Math.max(60, height - 40 - xLayout.bottomPadding);
  const xAxis: any = config?.showXAxis === false ? false : {
    // x 轴不渲染标题：G2 默认把编码字段名（如 app_code）当轴标题，而底部 padding 只为旋转标签留高、
    // 不含标题行 → 标题溢出卡片下沿（用户反馈）。与 y 轴同口径：不编码物理列名当标题，
    // 需要轴名时由业务名配置，绝不把裸列名甩给用户（ui-resource-display / 物理名泄露）。
    title: false,
    // 旋转/截断一律由 resolveXAxisLabelLayout 裁决，不再交给 G2 自决：
    // 显式 padding 下它的 labelAutoRotate 永远算不过碰撞检测（见该函数注释），等于没开。
    labelAutoRotate: false,
    labelAutoHide: xLayout.hideWhenOverlap,
    // size 即轴带高度：与 padding[2] 同值，G2 的碰撞消解才知道标签真有多少地方可摆
    size: xLayout.bottomPadding,
    ...(xLayout.rotate ? { labelTransform: `rotate(${xLayout.rotate})` } : {}),
    // 超宽标签截断（完整值仍在 tooltip 里），避免长 URL/长名称溢出画布
    ...(xLayout.truncate
      ? { labelFormatter: (v: any) => truncateToWidth(String(v), xLayout.maxLabelWidth, xLabelFontSize) }
      : {}),
    ...xAxisGrid,
    ...(config?.axisLine === false ? { line: false } : {}),
    ...(config?.axisTick === false ? { tick: false } : {}),
    style: styledAxisLabel(axisLabelStyle),
  };

  // Build spec based on chart type
  const baseSpec: any = {
    width,
    height,
    autoFit: false,
    theme: {
      type: isDark ? 'classicDark' : 'classic',
      // 未编码 color 的单系列走 theme.color，分组系列才走色盘。
      color: colors[0],
      category10: colors,
      category20: [...colors, ...colors],
      // 放在主题内，避免被各图表的 mark style 覆盖。
      view: { viewFill: bgColor },
      axis: {
        labelFill: subTextColor, labelOpacity: 1,
        titleFill: textColor, titleOpacity: 1,
        gridStroke: borderColor, gridStrokeOpacity: 1,
        lineStroke: borderColor, lineStrokeOpacity: 1,
        tickStroke: borderColor, tickOpacity: 1,
      },
      legendCategory: {
        itemLabelFill: subTextColor, itemLabelFillOpacity: 1,
        itemValueFill: subTextColor, itemValueFillOpacity: 1,
        titleFill: textColor, titleFillOpacity: 1,
      },
      legendContinuous: {
        labelFill: subTextColor, labelFillOpacity: 1,
        titleFill: textColor, titleFillOpacity: 1,
      },
      tooltip: {
        css: {
          '.g2-tooltip': {
            'background-color': tooltipBg,
            color: tooltipText,
            border: `1px solid ${borderColor}`,
            'border-radius': '8px',
            'font-family': 'inherit',
            'box-shadow': '0 6px 16px rgb(0 0 0 / 0.12)',
          },
          '.g2-tooltip-title': { color: subTextColor },
          // 数值/名称显式取 popover-foreground，G2 默认黑色在深色 popover 上会看不见。
          '.g2-tooltip-list-item-name-label': { color: tooltipText },
          '.g2-tooltip-list-item-value': { color: tooltipText, 'font-weight': '600' },
        },
      },
    },
    padding: [40, XAXIS_SIDE_PADDING, xLayout.bottomPadding, yLayout.leftPadding],
    style: {
      viewFill: bgColor,
    },
  };

  // 多系列/时间聚合已算出「全局排序的完整类目序列」时，把 cat 轴域钉成它，
  // 避免扁平化跳过空点导致的类目首现顺序错乱（时间类目被打乱）。单系列不设置，维持原样。
  const xScaleDomain = xDomain && xDomain.length ? { x: { domain: xDomain } } : {};

  switch (chartType) {
    case 'combo': {
      const combo = comboSeriesSpec(config, columns, rows, colors);
      const names = combo.series.map(s => s.name);
      const paletteRange = combo.series.map(s => s.color);
      const legendPos = ['top', 'bottom', 'left', 'right'].includes(String(config?.legend)) ? String(config.legend) : 'top';
      const legendOff = config?.legend === false || config?.htmlLegend === true;
      const legendBand = !legendOff && (legendPos === 'top' || legendPos === 'bottom')
        ? Math.max(28, Math.min(resolveLegendBandHeight(names, { width, fontSize: 12 }) + LEGEND_CROSS_PADDING, Math.round(height * 0.3)))
        : 0;
      const leftVals = combo.series.filter(s => !s.right).flatMap(s => s.data.map(d => d.__y));
      const rightVals = combo.series.filter(s => s.right).flatMap(s => s.data.map(d => d.__y));
      const leftPad = leftVals.length ? resolveYAxisLabelLayout(leftVals, { width, fontSize: xLabelFontSize }).leftPadding : XAXIS_SIDE_PADDING;
      const rightPad = rightVals.length ? resolveYAxisLabelLayout(rightVals, { width, fontSize: xLabelFontSize }).leftPadding : XAXIS_SIDE_PADDING;
      const comboLeftAxis = config?.showYAxis === false ? false : { ...yAxis, labelFormatter: (v: any) => formatAxisNumber(v) };
      const rightAxis: any = {
        position: 'right', title: false, grid: false, line: false, tick: false,
        labelFormatter: (v: any) => formatAxisNumber(v),
        style: { ...axisLabelStyle, lineStrokeOpacity: 0, tickOpacity: 0 },
      };
      const barCount = combo.series.filter(s => s.kind === 'bar').length;
      const barMaxWidth = Number(config.barMaxWidth) > 0 ? Number(config.barMaxWidth) : 36;
      const lineWidth = Number(config.lineWidth) > 0 ? Number(config.lineWidth) : 2.5;
      const areaLineWidth = Number(config.areaStrokeWidth) > 0 ? Number(config.areaStrokeWidth) : 2;
      const children: any[] = [];
      for (const s of combo.series) {
        const rightOpts: any = s.right
          ? { scale: { y: { independent: true } }, axis: { y: rightAxis } }
          : {};
        const tip = { items: [{ field: '__y', name: s.name }] };
        if (s.kind === 'bar') {
          children.push({
            type: 'interval',
            data: s.data,
            encode: { x: '__x', y: '__y', color: '__s' },
            style: { ...barBodyStyle(config, [s.color], s.data, '__s'), maxWidth: barMaxWidth },
            tooltip: tip,
            ...(barCount > 1 ? { transform: [{ type: 'dodgeX' }] } : {}),
            ...rightOpts,
          });
        } else if (s.kind === 'area') {
          // 面积铺底（出色块图例）+ 同色描边线（出 tooltip）：与 case 'line' areaFill 同口径，悬浮不重复两行
          children.push({
            type: 'area',
            data: s.data,
            encode: { x: '__x', y: '__y', color: '__s', shape: config.smooth === false ? 'area' : 'smooth' },
            style: { fillOpacity: config.areaOpacity ?? 0.12 },
            tooltip: false,
            ...rightOpts,
          });
          children.push({
            type: 'line',
            data: s.data,
            encode: { x: '__x', y: '__y' },
            style: { stroke: s.color, lineWidth: areaLineWidth },
            tooltip: tip,
            legend: { color: false },
            ...rightOpts,
          });
        } else {
          children.push({
            type: 'line',
            data: s.data,
            encode: { x: '__x', y: '__y', color: '__s', shape: config.smooth === false ? 'line' : 'smooth' },
            style: { lineWidth },
            tooltip: tip,
            ...rightOpts,
          });
        }
      }
      return {
        ...baseSpec,
        type: 'view',
        padding: [
          config?.htmlLegend === true ? 4 : (legendPos === 'top' && !legendOff ? Math.max(28, legendBand) : 12),
          rightPad,
          legendPos === 'bottom' && !legendOff ? Math.max(xLayout.bottomPadding, legendBand) : xLayout.bottomPadding,
          leftPad,
        ],
        scale: { x: { type: 'band', domain: combo.xDomain }, color: { domain: names, range: paletteRange } },
        axis: { x: xAxis, y: comboLeftAxis },
        legend: legendOff ? false : {
          color: {
            position: legendPos, title: false, itemMarker: 'square', itemMarkerSize: 10,
            itemLabelStyle: { ...legendLabelStyle, fontSize: 12 },
            ...(legendBand ? { size: legendBand } : {}),
          },
        },
        interaction: { tooltip: { shared: true } },
        children,
      };
    }

    case 'bar': {
      const barSpec: any = {
        ...baseSpec,
        type: 'interval',
        data: processedData,
        encode: { x: xCol, y: yCol, color: seriesField || undefined },
        // 多系列默认**分组**（每系列一根柱、各自取色）：G2 的 interval 带 color 时默认堆叠，
        // 会把几个系列挤进同一根柱、读不出谁是谁（2026-11-10 反馈，参考图为分组柱）。
        // 真要累计口径（部分与整体）在图表配置里切「堆叠」，不静默替人决定。
        ...(seriesField && config?.seriesLayout !== 'stack'
          ? { transform: [{ type: 'dodgeX' }] } : {}),
        axis: {
          x: xAxis,
          y: yAxis,
        },
        scale: { ...xScaleDomain, color: { range: colors } },
        style: barBodyStyle(config, colors, processedData, seriesField),
        labels: config?.showLabel ? [{ text: yCol, style: { fill: textColor } }] : [],
        interaction: { tooltip: { shared: true } },
      };
      return withBarCap(barSpec, config, processedData, xCol, yCol, plotHeightHint);
    }

    case 'line': {
      const lineEncode = { x: xCol, y: yCol, color: seriesField || undefined, shape: config?.smooth === false ? undefined : 'smooth' };
      if (config?.areaFill) return {
        ...baseSpec, type: 'view', data: processedData,
        scale: { ...xScaleDomain, color: { range: colors } },
        axis: { x: xAxis, y: yAxis },
        children: [
          // 面积只铺底，tooltip 由 line mark 出：两个 mark 都挂默认 tooltip 会让悬浮框里
          // 每个系列出现两行同值（用户反馈「users 9509」重复两行）。
          { type: 'area', tooltip: false, encode: { x: xCol, y: yCol, color: seriesField || undefined, shape: config.smooth === false ? 'area' : 'smooth' }, style: areaFillStyle(config, colors, processedData, seriesField || null, 0.15) },
          { type: 'line', encode: { x: xCol, y: yCol, color: seriesField || undefined, shape: config.smooth === false ? 'line' : 'smooth' }, style: { lineWidth: config.lineWidth ?? 2, ...(config.glow ? { shadowColor: colors[0], shadowBlur: 8 } : {}) } },
          // 单点时 area/line 都画不出形状，叠加圆点兜住可见性
          ...(isSparseSeries(processedData, xCol) ? [visiblePointMark(lineEncode)] : []),
        ],
        // 与单 mark 的线/面同口径：同一 x 上把所有系列列在一个悬浮框里
        interaction: { tooltip: { shared: true } },
      };
      return ensureVisiblePoints({
        ...baseSpec,
        type: 'line',
        data: processedData,
        encode: lineEncode,
        axis: {
          x: xAxis,
          y: yAxis,
        },
        scale: { ...xScaleDomain, color: { range: colors } },
        style: { lineWidth: config?.lineWidth ?? 2 },
        interaction: { tooltip: { shared: true } },
      }, processedData, xCol);
    }

    case 'area':
      return ensureVisiblePoints({
        ...baseSpec,
        type: 'area',
        data: processedData,
        encode: { x: xCol, y: yCol, color: seriesField || undefined, shape: config?.smooth === false ? undefined : 'smooth' },
        axis: {
          x: xAxis,
          y: yAxis,
        },
        scale: { ...xScaleDomain, color: { range: colors } },
        style: areaFillStyle(config, colors, processedData, seriesField || null),
        interaction: { tooltip: { shared: true } },
      }, processedData, xCol);

    case 'pie': {
      const pieData = rows.map(r => ({
        name: String(r[xCol]),
        value: Number(r[yCol]) || 0,
      }));
      // theta 坐标是 Transpose+Polar：x 通道落在「半径」维度、y 通道落在「角度」维度。
      // 曾经这里编码了 x='name'，后果是（历史缺陷，截图表现为“环细如发丝 + 标签糊成一团”）：
      //  ① 每个切片只占 1/类目数 的一段同心细环（8 个类目时环粗只剩几像素），而不是整段半径；
      //  ② stackY 默认按 x 分组，各自独立堆叠 → 角度按「值/最大值」而不是「值/总和」，
      //     各切片角度之和 > 360° 互相叠压，小切片全挤在同一角度区间，外围标签必然重叠。
      // 正确写法只编码 y + color，x 由 G2 的 MaybeZeroX 补常量 0 → 切片占满 [inner, outer]、角度累加。
      // innerRadius 按「占外半径的比例」理解（上界 0.75：环粗不得退化到发丝；0 = 实心饼），
      // 并等比跟随下面的 outerRadius —— 主题包写 0.58 就仍是“环粗 = 外半径的 42%”，
      // 不会因为给标签让位而把环越改越细（字模/主题包实际取值 0.4~0.6）。
      const rawInner = Number(config?.innerRadius);
      const innerRatio = Number.isFinite(rawInner) ? Math.max(0, Math.min(0.75, rawInner)) : 0.4;
      // 外半径给标签留环带：写满 1 时 spider 标签列贴画布左右边缘，长名字被裁成残字。
      const showPieLabel = config?.showLabel !== false;
      const outerRadius = showPieLabel ? 0.72 : 0.9;
      const innerRadius = innerRatio * outerRadius;
      const pieLabelSize = Number.parseFloat(config?.axisLabelSize ?? '') || 11;
      // 图例方位规范化：只认四方位名；true/未配按右侧（非 top/bottom 即竖排，不占轴带）
      const legendPosition = config?.legend === false ? false
        : (['top', 'bottom', 'left', 'right'].includes(String(config?.legend)) ? String(config?.legend) : 'right');
      // 横排图例（top/bottom）住在 padding 轴带里，带高不足时多出的行会被分页/画到画布外
      //（用户反馈「左下角图例被挡住，只剩一条 name」）。按条目标签估宽分行后回推轴带高度，
      // 且同一个值必须同时写进 padding 与图例 size —— 只改一处 G2 仍按默认 40px 排版。
      const legendBandRaw = legendPosition === 'top' || legendPosition === 'bottom'
        ? resolveLegendBandHeight(pieData.map(d => d.name), {
            width, fontSize: Number(legendLabelStyle.fontSize) || 11,
          })
        : 0;
      // 图例最多吃掉四成图高：类目极多时不把饼挤没（超出的行由 G2 自己的翻页箭头接管，看得见摸得着）
      const legendBandHeight = legendBandRaw
        ? Math.max(20, Math.min(legendBandRaw, Math.round(height * 0.4) - LEGEND_CROSS_PADDING))
        : 0;
      // G2 把图例放在轴带内的 crossPadding 之后，带高 = 图例高 + crossPadding 才不让它滑出画布
      const legendBandOuter = legendBandHeight ? legendBandHeight + LEGEND_CROSS_PADDING : 0;
      return {
        ...baseSpec,
        type: 'interval',
        data: pieData,
        encode: { y: 'value', color: 'name' },
        transform: [{ type: 'stackY' }],
        coordinate: { type: 'theta', innerRadius, outerRadius },
        scale: { color: { range: colors } },
        style: { stroke: bgColor, lineWidth: 2 },
        // 图例占用的轴带与 baseSpec 的固定留白取大值：右侧/左侧图例不影响上下版式
        padding: [
          legendPosition === 'top' ? Math.max(40, legendBandOuter) : 40,
          XAXIS_SIDE_PADDING,
          legendPosition === 'bottom' ? Math.max(xLayout.bottomPadding, legendBandOuter) : xLayout.bottomPadding,
          yLayout.leftPadding,
        ],
        // spider 布局：标签按左右两列竖向避让（dodgeY）并保留引导线锚在弧上，
        // 放不下时才隐藏（值仍在 tooltip/图例里）；单纯 overlapDodgeY 会把引导线整条拖离切片。
        labels: showPieLabel ? [{
          text: (d: any) => truncateToWidth(String(d.name), PIE_LABEL_MAX_WIDTH, pieLabelSize),
          position: 'spider',
          style: { fontSize: pieLabelSize, fill: textColor },
          connector: true,
          connectorStroke: borderColor,
          connectorLineWidth: 1,
          connectorLength: 8,
          connectorLength2: 8,
          connectorDistance: 4,
          labelHeight: Math.round(pieLabelSize * 1.6),
        }] : [],
        legend: legendPosition === false ? false : {
          color: {
            position: legendPosition,
            // color 编码的是中转字段 'name'，G2 会把它当图例标题渲染（截图中被裁剩的粗体 "name"），显式关掉
            title: false,
            itemLabelStyle: legendLabelStyle,
            // 横排图例的内容高与 padding 同源：G2 默认 size 40，多行条目会溢出轴带
            ...(legendBandHeight ? { size: legendBandHeight } : {}),
          },
        },
        interaction: { tooltip: {} },
      };
    }

    case 'scatter':
      return {
        ...baseSpec,
        type: 'point',
        data: processedData,
        encode: { x: xCol, y: yCol, color: seriesField || undefined },
        scale: { color: { range: colors } },
        style: { r: 4, opacity: 0.7 },
        axis: {
          x: xAxis,
          y: yAxis,
        },
        interaction: { tooltip: {} },
      };

    case 'radar': {
      const radarCols = columns.filter(c => typeof rows[0]?.[c] === 'number').slice(0, 8);
      const radarData: any[] = [];
      rows.slice(0, 5).forEach(r => {
        radarCols.forEach(col => {
          radarData.push({ name: col, value: Number(r[col]) || 0, category: String(r[xCol]) });
        });
      });
      return {
        ...baseSpec,
        type: config?.areaOpacity != null ? 'area' : 'line',
        data: radarData,
        encode: { x: 'name', y: 'value', color: 'category' },
        // 极坐标：竖向渐隐没有方向可言（"上深下浅"会随角度绕圈），这里刻意不套 areaFillStyle
        coordinate: { type: 'polar' },
        scale: { color: { range: colors } },
        style: { lineWidth: config?.lineWidth ?? 2, fillOpacity: config?.areaOpacity ?? 0 },
        axis: { x: xAxis, y: yAxis },
        // color 编码的是中转字段 'category'，不拿它当图例标题（与饼图 'name' 同口径）
        legend: { color: { title: false, itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'gauge': {
      const input = Number(rows[0]?.[yCol]);
      const val = Number.isFinite(input) ? input : 0;
      const maximum = Number(config?.maxValue);
      // G2 使用 target/total；未配置量程时兼容比例值与百分数。
      const total = Number.isFinite(maximum) && maximum > 0 ? maximum : (val >= 0 && val <= 1 ? 1 : Math.max(100, val));
      const thresholds = Array.isArray(config?.thresholds)
        ? [...new Set<number>(config.thresholds.filter((t: any) => typeof t === 'number' && t > 0 && t < 1))].sort((a, b) => a - b).map(t => t * total).concat(total)
        : [total];
      return {
        ...baseSpec,
        type: 'gauge',
        // G2 5.x 的复合 mark 把 mark 上的**对象** data 一律当数据源描述符处理：
        // normalizedDataSource 会把它当成 { ...字段, type: 'inline' }，inline 连接器只读 `.value`，
        // 本仓装的 5.4.8 读到的是 undefined → 复合层解包后 Gauge 拿到空 data，target=undefined，
        // 渲染期崩在 target.toString()（实机报错即「Cannot read properties of undefined (reading 'toString')」）。
        // 必须显式包一层 value（G2 自己的数据源形态），对象才会原样交给 Gauge mark。
        data: { value: { target: Math.max(0, Math.min(val, total)), total, thresholds } },
        style: {
          pointerShape: 'pointer',
          pinShape: 'circle',
          textFill: config?.valueColor || textColor,
          textFontSize: 24,
          textFontWeight: '600',
        },
        scale: { color: { range: colors } },
        // G2 仪表盘内部用 color 字段区分「阈值环段」(0/1/2) 与「指针」(target)，视图层会据此
        // 自动生成图例——mark 自带的 DEFAULT legend:false 拦不住它（实测 5.4.8），于是卡片左上角
        // 冒出一排「0 1 2 target」这种内部色值，对用户没有任何意义。必须在 spec 根层显式关掉。
        legend: false,
      };
    }

    case 'funnel': {
      const funnelData = rows.map(r => ({
        action: String(r[xCol]),
        pv: Number(r[yCol]) || 0,
      })).sort((a, b) => b.pv - a.pv);

      return {
        ...baseSpec,
        type: 'interval',
        data: funnelData,
        encode: { x: 'action', y: 'pv', color: 'action', shape: 'funnel' },
        transform: [{ type: 'symmetryY' }],
        scale: { x: { padding: 0 }, color: { range: colors } },
        coordinate: { transform: [{ type: 'transpose' }] },
        axis: false,
        style: { stroke: bgColor, lineWidth: 1, ...(config?.gradient ? { fill: (d: any) => {
          const i = Math.max(0, funnelData.findIndex(row => row.action === d.action));
          return `l(0) 0:${colors[i % colors.length]} 1:${colors[(i + 1) % colors.length]}`;
        } } : {}) },
        labels: [{
          text: (d: any) => `${d.action}\n${d.pv}`,
          position: 'inside',
          transform: [{ type: 'contrastReverse' }],
          style: { fill: '#fff', fontSize: 11 }
        }],
        legend: { color: { position: 'right', title: false, itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'heatmap': {
      const valCols = columns.filter(c => typeof rows[0]?.[c] === 'number').slice(0, 10);
      const heatData: any[] = [];
      rows.forEach(r => {
        valCols.forEach(vc => {
          heatData.push({ x: String(r[xCol]), y: vc, value: Number(r[vc]) || 0 });
        });
      });
      return {
        ...baseSpec,
        type: 'cell',
        data: heatData,
        encode: { x: 'x', y: 'y', color: 'value' },
        scale: { color: { range: colors } },
        style: { inset: 1 },
        labels: [{ text: 'value', style: { fill: textColor, fontSize: 10 } }],
        axis: {
          x: xAxis,
          y: yAxis,
        },
        legend: { color: { position: 'right', itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'text_display': {
      // Text display for count/KPI metrics with optional YoY/MoM comparison
      const value = rows.length > 0 ? Number(rows[0][yCol]) || 0 : 0;

      // Format value
      const formatValue = (val: number, fmt?: string) => {
        switch (fmt) {
          case 'percent': return `${val.toFixed(1)}%`;
          case 'currency': return `¥${val.toLocaleString()}`;
          case 'raw': return String(val);
          default: return val.toLocaleString();
        }
      };

      const prefix = config?.valuePrefix || '';
      const suffix = config?.valueSuffix || '';
      const valueFontSize = config?.valueFontSize || 48;
      const formattedValue = `${prefix}${formatValue(value, config?.valueFormat)}${suffix}`;

      // YoY (同比) comparison
      const yoyColumn = config?.yoyColumn;
      const yoyValue = yoyColumn && rows.length > 0 ? Number(rows[0][yoyColumn]) : null;
      const yoyChange = yoyValue && yoyValue !== 0 ? ((value - yoyValue) / yoyValue * 100) : null;

      // MoM (环比) comparison
      const momColumn = config?.momColumn;
      const momValue = momColumn && rows.length > 0 ? Number(rows[0][momColumn]) : null;
      const momChange = momValue && momValue !== 0 ? ((value - momValue) / momValue * 100) : null;

      const showComparison = config?.showComparison !== false;
      const deltaText = showComparison
        ? [
            yoyChange !== null ? `同比 ${yoyChange >= 0 ? '↑' : '↓'} ${Math.abs(yoyChange).toFixed(1)}%` : '',
            momChange !== null ? `环比 ${momChange >= 0 ? '↑' : '↓'} ${Math.abs(momChange).toFixed(1)}%` : '',
          ].filter(Boolean).join('  |  ')
        : '';
      const layout = kpiNumberLayout({ width, height, valueText: formattedValue, deltaText, baseValueFontSize: valueFontSize });
      const deltaColor = (yoyChange !== null && yoyChange >= 0) || (momChange !== null && momChange >= 0)
        ? '#52c41a'
        : (yoyChange !== null && yoyChange < 0) || (momChange !== null && momChange < 0)
          ? '#ff4d4f'
          : textColor;

      return {
        ...baseSpec,
        padding: layout.padding,
        type: 'view',
        children: [
          // Main value
          {
            type: 'text',
            data: { value: null },
            style: {
              text: formattedValue,
              x: layout.cx,
              y: layout.value.y,
              fontSize: layout.value.fontSize,
              fontWeight: 'bold',
              fill: config?.valueColor || textColor,
              textAlign: 'center',
            },
          },
          // Comparison labels
          ...(layout.delta ? [
            {
              type: 'text',
              data: { value: null },
              style: {
                text: deltaText,
                x: layout.cx,
                y: layout.delta.y,
                fontSize: layout.delta.fontSize,
                fill: deltaColor,
                textAlign: 'center',
              },
            },
          ] : []),
        ],
      };
    }

    case 'big_number_trend': {
      const total = rows.reduce((sum, r) => sum + (Number(r[yCol]) || 0), 0);
      const valueText = total.toLocaleString();

      // 趋势线与环比都要一根**与数值列不同**的 x 列（时间/类目）：只有一列数值时不强画折线
      // —— 单点折线画不出形状，还会把 undefined 塞进 encode 触发 G2 的英文报错；
      // 没有时间/类目轴时环比也无从谈起（拿行序当周期比 = 编数字），一并不给。
      const trendX = xCol && xCol !== yCol && columns.includes(xCol) ? xCol : '';
      const hasTrend = !!trendX && rows.length >= 2;

      // ── 环比取桶：末桶是「进行中周期」（当月/今天…）时必须跳过 ──────────────
      // 半截桶 vs 完整桶必然假跳水（2026-11-28 实测 -78%，按天对齐实际 +7%；
      // 月初打开更会算出 -99%）。对「已完成」这类状态滞后指标更失真：新单还没
      // 流转到完成态，当月值怎么等都追不上整月。
      // 键可解析才做判断；解析不出（如 "Jan"）或形状未知 → 维持旧口径，不猜。
      const grain = String(config?.time_grain || config?.grain || '').toLowerCase();
      const ends = hasTrend ? rows.map(r => timeBucketEnd(r[trendX], grain)) : [];
      const resolved = hasTrend && ends.every(e => e !== null);
      // 后端不保证 GROUP BY 输出有序：可解析时按时间升序取桶，否则维持原序
      const order = resolved
        ? rows.map((_, i) => i).sort((a, b) => ends[a]!.getTime() - ends[b]!.getTime() || a - b)
        : rows.map((_, i) => i);
      const n = hasTrend ? order.length : 0;
      const now = Date.now();
      const valAt = (i: number) => Number(rows[order[i]][yCol]) || 0;
      const endAt = (i: number) => ends[order[i]]!;
      // 默认取末两桶；末桶周期没过完 → 跳到前两桶用两个完整周期比
      let from = n - 1, to = n - 2, skipped = false;
      if (resolved && n >= 1 && endAt(n - 1).getTime() > now) { skipped = true; from = n - 2; to = n - 3; }
      // 可比前提：开关没关 + 两个桶都在 + 都已完结（键解析不出时不查完结性=旧行为）。
      // 跳过后不足两个完整桶 → 不显示环比：宁可不给，不编数字。
      const comparable = hasTrend && config?.showComparison !== false && n >= 2 && from >= 0 && to >= 0
        && (!resolved || (endAt(from).getTime() <= now && endAt(to).getTime() <= now));

      let deltaText = '';
      let isUp = true;
      if (comparable) {
        const lastVal = valAt(from), prevVal = valAt(to);
        isUp = lastVal >= prevVal;
        const changePercent = prevVal ? ((lastVal - prevVal) / prevVal * 100).toFixed(1) : '0';
        // 跳过进行中桶 = 换了基期，必须显式标注，不得静默换口径（no-silent-degradation）
        deltaText = `${isUp ? '↑' : '↓'} ${changePercent}%`
          + (skipped ? i18nTr('k_60816f2fb6') : '');
      }
      const layout = kpiNumberLayout({ width, height, valueText, deltaText });

      return {
        ...baseSpec,
        padding: layout.padding,
        type: 'view',
        children: [
          // 趋势线先画、文字后画：旧顺序把 line 放在最后，折线会压在数值与涨幅上；
          // 收紧上下留白后折线铺满整卡，遮挡更明显 —— 数值才是这张图的主读信息。
          // 没有 x 维度（单列数值）时不画折线：只留数值与（不可比时不出的）涨幅。
          ...(hasTrend ? [{
            type: 'line',
            data: processedData,
            encode: { x: trendX, y: yCol },
            style: { stroke: colors[0], lineWidth: 2 },
            axis: false,
          }] : []),
          {
            type: 'text',
            data: { value: null },
            style: {
              text: valueText,
              x: layout.cx,
              y: layout.value.y,
              fontSize: layout.value.fontSize,
              fontWeight: 'bold',
              fill: config?.valueColor || textColor,
              textAlign: 'center',
            },
          },
          // 环比行可能为空（关了开关 / 没有两个完整桶可比）→ 无 delta 时整块不画
          ...(layout.delta ? [{
            type: 'text',
            data: { value: null },
            style: {
              text: deltaText,
              x: layout.cx,
              y: layout.delta.y,
              fontSize: layout.delta.fontSize,
              fill: isUp ? '#52c41a' : '#ff4d4f',
              textAlign: 'center',
            },
          }] : []),
        ],
      };
    }

    case 'timeseries_line':
    case 'timeseries_bar':
    case 'timeseries_area': {
      const timeCol = config?.timeCol || xCol;
      const valCol = config?.valCol || yCol;
      const tsGroupCol = detectGroupColumn(columns, rows, config);
      const tsHasGroups = tsGroupCol && ['timeseries_line', 'timeseries_bar', 'timeseries_area'].includes(chartType);

      let tsData = rows;
      if (isTimeColumn(rows.map(r => r[timeCol]))) {
        tsData = [...rows].sort((a, b) => {
          const da = parseTime(a[timeCol]);
          const db = parseTime(b[timeCol]);
          if (da && db) return da.getTime() - db.getTime();
          return 0;
        });
      }

      const isBar = chartType === 'timeseries_bar';
      const isArea = chartType === 'timeseries_area';

      const chartTypeG2 = isBar ? 'interval' : isArea ? 'area' : 'line';
      // 字模样式对时序族同样生效(与 bar/line/area 分支同口径, 统一走 barBodyStyle):
      // 圆角/渐隐/渐变/标签/线宽/平滑/面积透明度全部消费 config(resolveChartDesign 从主题包注入),
      // 曾经写死 radius 4/lineWidth 2 不看 gradient —— 科技风柱状图没有渐变就是这里丢的

      const tsSpec: any = {
        ...baseSpec,
        type: chartTypeG2,
        data: tsData,
        encode: {
          x: timeCol, y: valCol, color: tsHasGroups ? tsGroupCol! : undefined,
          shape: isBar ? undefined : (config?.smooth === false ? undefined : 'smooth'),
        },
        axis: {
          x: xAxis,
          y: yAxis,
        },
        scale: { color: { range: colors } },
        // 时序柱与 bar 同口径：多系列默认分组，填充按系列取色（写死 colors[0] 会把系列洗成同色）
        ...(isBar && tsHasGroups && config?.seriesLayout !== 'stack'
          ? { transform: [{ type: 'dodgeX' }] } : {}),
        style: isBar
          ? barBodyStyle(config, colors, tsData, tsHasGroups ? tsGroupCol : null)
          : { lineWidth: config?.lineWidth ?? 2,
              // 面积族与 area 分支同一口径（默认竖向渐隐，系列各自取色）；纯线不填底
              ...(isArea ? areaFillStyle(config, colors, tsData, tsHasGroups ? tsGroupCol : null) : { fillOpacity: 0 }),
              ...(config?.glow ? { shadowColor: colors[0], shadowBlur: 8 } : {}) },
        labels: isBar && config?.showLabel ? [{ text: valCol, style: { fill: textColor } }] : [],
        interaction: { tooltip: { shared: true } },
      };
      // 柱状单点本身可见；线/面单点画不出形状，叠加圆点
      return isBar
        ? withBarCap(tsSpec, config, tsData, timeCol, valCol, plotHeightHint)
        : ensureVisiblePoints(tsSpec, tsData, timeCol);
    }

    case 'tree':
    case 'treemap': {
      const nameCol = config?.nameCol || columns.find(c => typeof rows[0]?.[c] === 'string') || columns[0];
      const valCol = config?.valCol || columns.find(c => typeof rows[0]?.[c] === 'number') || columns[1];
      const parentCol = config?.parentCol || columns.find(c => typeof rows[0]?.[c] === 'string' && c !== nameCol);

      let treeData: any[];
      if (parentCol) {
        const nodeMap: Record<string, any> = {};
        rows.forEach(r => {
          const name = String(r[nameCol]);
          nodeMap[name] = { name, value: Number(r[valCol]) || 0, children: [] };
        });
        rows.forEach(r => {
          const parent = String(r[parentCol]);
          const name = String(r[nameCol]);
          if (nodeMap[parent] && parent !== name) {
            nodeMap[parent].children.push(nodeMap[name]);
          }
        });
        const roots = rows.filter(r => !nodeMap[String(r[parentCol])] || String(r[parentCol]) === String(r[nameCol]));
        treeData = roots.length > 0 ? [nodeMap[String(roots[0][nameCol])]] : [{ name: 'root', children: Object.values(nodeMap) }];
      } else {
        treeData = rows.map(r => ({ name: String(r[nameCol]), value: Number(r[valCol]) || 0 }));
      }

      return {
        ...baseSpec,
        type: chartType === 'tree' ? 'tree' : 'treemap',
        data: { value: { children: treeData } },
        encode: { value: 'value' },
        scale: { color: { range: colors } },
        style: { labelFill: textColor, labelFontSize: 12, labelFontWeight: '600' },
        legend: { color: { itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'waterfall': {
      const categoryCol = config?.categoryCol || xCol;
      const valCol = config?.valCol || yCol;
      let cumulative = 0;
      const waterfallData = rows.map((r, i) => {
        const val = Number(r[valCol]) || 0;
        if (i === 0) {
          cumulative = val;
          return { [categoryCol]: String(r[categoryCol]), start: 0, end: val, value: val };
        }
        const start = cumulative;
        cumulative += val;
        return { [categoryCol]: String(r[categoryCol]), start, end: cumulative, value: val };
      });

      return {
        ...baseSpec,
        type: 'interval',
        data: waterfallData,
        encode: { x: categoryCol, y: ['start', 'end'], color: (d: any) => d.value >= 0 ? 'increase' : 'decrease' },
        scale: { color: { domain: ['increase', 'decrease'], range: ['#52c41a', '#ff4d4f'] } },
        // 瀑布柱的填充色由涨跌语义色决定, 不吃 barFade/barCap(主题包主色会抹掉增减区分), 只共用圆角+跨色渐变口径
        style: { radiusTopLeft: Number.parseFloat(config?.borderRadius ?? 4) || 0, radiusTopRight: Number.parseFloat(config?.borderRadius ?? 4) || 0,
          ...(config?.gradient ? { fill: `l(270) 0:${colors[0]} 1:${colors[1] || colors[0]}` } : {}) },
        labels: config?.showLabel ? [{ text: yCol, style: { fill: textColor } }] : [],
        axis: {
          x: xAxis,
          y: yAxis,
        },
        legend: { color: { itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'sankey': {
      // 桑基要的是「源 / 目标 / 数值」三件，而选择框只给通用 X/Y/分组：按 X=源、分组=目标、Y=数值对齐。
      // 凑不齐三件就不画（旧写法把 targetCol 兜到 columns[1]，那往往是数值列 →
      // 生成一个“节点名叫数字”的假图，或整幅空白）。
      const stringCols = columns.filter(c => typeof rows[0]?.[c] === 'string');
      const numberCols = columns.filter(c => typeof rows[0]?.[c] === 'number');
      const sourceCol = config?.sourceCol || config?.xCol || stringCols[0];
      const targetCol = config?.targetCol || config?.groupCol
        || stringCols.find(c => c !== sourceCol) || (typeof rows[0]?.[config?.yCol] === 'string' ? config?.yCol : undefined);
      const valueCol = config?.valueCol
        || (numberCols.includes(config?.yCol) ? config?.yCol : undefined) || numberCols[0];
      if (!sourceCol || !targetCol || !valueCol || targetCol === sourceCol) {
        throw new Error('桑基图需要「源」与「目标」两列文本加一列数值，当前数据凑不齐（可改用其它图型或补上目标列）');
      }

      const links = rows.map(r => ({
        source: String(r[sourceCol]),
        target: String(r[targetCol]),
        value: Number(r[valueCol]) || 0,
      }));

      return {
        ...baseSpec,
        type: 'view',
        children: [{
          type: 'sankey',
          // data 只传边数组，不传 {nodes, links} 对象：G2 5.4 的 sankey 拿到对象形态时整幅静默不画
          // （无报错无告警、彩色像素为 0，2026-11-10 浏览器实测定位）。节点由 G2 按边端点自己派生成
          // {key}，正好和它默认的 nodeId = d => d.key 对齐；手写 nodes 反而要自己保证字段叫 key
          // （旧写法造 {name} 时 d3-sankey 直接抛 “missing: xxx”，也是整幅空白）。
          data: links,
          // encode 只被 initializeData 读 source/target/value（默认取 d.source/d.target），
          // x/y 字段对布局不起作用，留着只会让人以为它们在控位。
          // linkColor：给带子按「源节点」取色。不写时 G2 把所有边刷成 #aaa@50%（在浅底上正好是
          // 一片 212,212,212），多条边完全糊在一起看不出谁到谁（浏览器实测对比：不写=全灰带，
          // 写=与源竖条同色系彩带）。注意这里必须传返回字符串的函数：传字段名 'source' 会拿到
          // 布局后的节点对象，G2 内部报 colorStr.indexOf is not a function。
          encode: { value: 'value', linkColor: (d: any) => String(d.source?.key ?? d.source ?? '') },
          style: { labelFill: textColor, labelFontSize: 12, labelFontWeight: '600' },
          interaction: { tooltip: {} },
        }],
      };
    }

    case 'boxplot': {
      const numCols = columns.filter(c => typeof rows[0]?.[c] === 'number');
      const dataCol = config?.dataCol || numCols[0] || columns[0];
      const categoryCol = config?.categoryCol || columns.find(c => typeof rows[0]?.[c] === 'string') || '';

      const calculateBoxStats = (values: number[]) => {
        const sorted = [...values].sort((a, b) => a - b);
        const n = sorted.length;
        return {
          min: sorted[0],
          q1: sorted[Math.floor(n * 0.25)],
          median: sorted[Math.floor(n * 0.5)],
          q3: sorted[Math.floor(n * 0.75)],
          max: sorted[n - 1],
        };
      };

      let boxData: any[];
      if (categoryCol) {
        const groups: Record<string, number[]> = {};
        rows.forEach(r => {
          const cat = String(r[categoryCol]);
          if (!groups[cat]) groups[cat] = [];
          groups[cat].push(Number(r[dataCol]) || 0);
        });
        boxData = Object.entries(groups).map(([cat, values]) => ({
          category: cat,
          ...calculateBoxStats(values),
        }));
      } else {
        const values = rows.map(r => Number(r[dataCol]) || 0);
        boxData = [{ category: dataCol, ...calculateBoxStats(values) }];
      }

      return {
        ...baseSpec,
        type: 'box',
        data: boxData,
        encode: { x: 'category', y: ['min', 'q1', 'median', 'q3', 'max'] },
        style: { stroke: colors[0], fill: colors[0], fillOpacity: 0.3 },
        axis: {
          x: xAxis,
          y: yAxis,
        },
        interaction: { tooltip: {} },
      };
    }

    case 'bubble': {
      const numCols = columns.filter(c => typeof rows[0]?.[c] === 'number');
      const bx = config?.xCol || numCols[0] || columns[0];
      const by = config?.yCol || numCols[1] || columns[1];
      const bSize = config?.sizeCol || numCols[2] || columns[2];
      const catCol = config?.categoryCol || columns.find(c => typeof rows[0]?.[c] === 'string');

      return {
        ...baseSpec,
        type: 'point',
        data: rows,
        encode: {
          x: bx,
          y: by,
          size: bSize,
          color: catCol || undefined,
        },
        scale: { color: { range: colors }, size: { range: [4, 20] } },
        style: { opacity: 0.7 },
        axis: {
          x: xAxis,
          y: yAxis,
        },
        legend: { color: { itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'calendar_heatmap': {
      const dateCol = config?.dateCol || columns.find(c => typeof rows[0]?.[c] === 'string') || columns[0];
      const valCol = config?.valCol || columns.find(c => typeof rows[0]?.[c] === 'number') || columns[1];

      return {
        ...baseSpec,
        type: 'cell',
        data: rows.map(r => ({ date: String(r[dateCol]), value: Number(r[valCol]) || 0 })),
        encode: { x: 'date', y: 'value', color: 'value' },
        scale: { color: { range: colors } },
        style: { inset: 1 },
        labels: [{ text: 'value', style: { fill: textColor, fontSize: 10 } }],
        axis: {
          x: xAxis,
          y: yAxis,
        },
        legend: { color: { position: 'right', itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'rose': {
      const roseData = rows.map(r => ({
        name: String(r[xCol]),
        value: Number(r[yCol]) || 0,
      }));
      return {
        ...baseSpec,
        type: 'interval',
        data: roseData,
        encode: { x: 'name', y: 'value', color: 'name' },
        coordinate: { type: 'polar' },
        scale: { color: { range: colors } },
        style: { stroke: bgColor, lineWidth: 1 },
        labels: [{ text: 'name', style: { fill: textColor, fontSize: 11 } }],
        legend: {
          color: {
            position: 'right',
            // color 编码的是中转字段 'name'，G2 会把它当图例标题渲染（对用户无意义），显式关掉
            title: false,
            itemLabelStyle: legendLabelStyle,
          },
        },
        interaction: { tooltip: {} },
      };
    }

    case 'radial_bar': {
      return {
        ...baseSpec,
        type: 'interval',
        data: processedData,
        encode: { x: xCol, y: yCol, color: seriesField || undefined },
        coordinate: { type: 'polar', innerRadius: 0.5 },
        scale: { color: { range: colors } },
        style: { stroke: bgColor, lineWidth: 1 },
        axis: {
          x: xAxis,
          y: yAxis,
        },
        legend: { color: { itemLabelStyle: legendLabelStyle } },
        interaction: { tooltip: {} },
      };
    }

    case 'word_cloud': {
      const wordData = rows.map(r => ({
        text: String(r[xCol]),
        value: Number(r[yCol]) || 0,
      }));
      return {
        ...baseSpec,
        type: 'wordCloud',
        data: wordData,
        encode: { text: 'text', color: 'text' },
        scale: { color: { range: colors } },
        style: { fontSize: [12, 48] },
        layout: { spiral: 'rectangular' },
        interaction: { tooltip: {} },
      };
    }

    case 'china_map':
    case 'world_map': {
      // Map charts require special handling - return a placeholder spec
      // The actual rendering will be done asynchronously in the component
      const nameCol = config?.nameCol || columns.find(c => typeof rows[0]?.[c] === 'string') || columns[0];
      const valueCol = config?.valueCol || columns.find(c => typeof rows[0]?.[c] === 'number') || columns[1];

      // Prepare data as a map for quick lookup
      const dataMap: Record<string, number> = {};
      rows.forEach(r => {
        const name = String(r[nameCol]);
        const value = Number(r[valueCol]) || 0;
        dataMap[name] = value;
      });

      return {
        ...baseSpec,
        type: 'geoView',
        _dataMap: dataMap,
        _nameCol: nameCol,
        _valueCol: valueCol,
        _textColor: textColor,
        _bgColor: bgColor,
        _colors: colors,
      };
    }

    case 'widget_decision': {
      // 看板「决策建议」控件：DOM 渲染、没有 G2 mark，但 `widget_style` 旋钮必须
      // 在这里被真实解析一次（字模/主题包/本图覆盖已在上游汇入 config.widgetStyle）。
      // 渲染面只消费这份结果、不再各自读 ws.*：两处读法必然漂移，“存了不生效”
      // 就从这里诞生（ui-vis-library-style.md §2）。
      const ws = config?.widgetStyle || {};
      return {
        type: 'html',
        _widget: 'decision',
        _chrome: {
          background: ws.backgroundColor || bgColor,
          color: ws.textColor || textColor,
          borderColor: ws.borderColor || borderColor,
          borderWidth: typeof ws.borderWidth === 'number' ? ws.borderWidth : 1,
          borderStyle: ws.borderStyle || 'solid',
          borderRadius: typeof ws.borderRadius === 'number' ? ws.borderRadius : 6,
          padding: ws.padding ?? '10px 12px',
          fontSize: typeof ws.fontSize === 'number' ? ws.fontSize : 13,
          height: typeof ws.height === 'number' && ws.height > 0 ? ws.height : undefined,
          opacity: ws.opacity,
          boxShadow: ws.boxShadow,
        },
      };
    }

    case 'table_value':
      // Rendered as HTML table in DashboardChartInner, not a G2 chart
      return { ...baseSpec, type: 'view', children: [] };

    default: {
      // Default to bar chart
      const spec: any = {
        ...baseSpec,
        type: 'interval',
        data: processedData,
        encode: { x: xCol, y: yCol, color: seriesField || undefined },
        // 兜底柱图与 bar 分支同口径（多系列分组 + 按系列取色），否则同一数据换图型就变堆叠同色
        ...(seriesField && config?.seriesLayout !== 'stack'
          ? { transform: [{ type: 'dodgeX' }] } : {}),
        axis: {
          x: xAxis,
          y: yAxis,
        },
        scale: { color: { range: colors } },
        style: barBodyStyle(config, colors, processedData, seriesField),
        labels: config?.showLabel ? [{ text: yCol, style: { fill: textColor } }] : [],
        interaction: { tooltip: { shared: true } },
      };
      return withBarCap(spec, config, processedData, xCol, yCol, plotHeightHint);
    }
  }
}

/** 控件按 paramKey 反查看板参数定义里的业务名（ui-resource-display.md：显示用 name，不拿内部键当主信息） */
function declaredParamLabel(dashboardId: number | undefined, key: string): string {
  if (!key) return '';
  const store = useDashboardStore.getState();
  const dash = store.dashboards?.find(d => d.id === (dashboardId ?? store.currentId));
  const hit = [...(dash?.params || []), ...(dash?.page_params || [])].find(p => p.name === key);
  return String(hit?.label || '').trim();
}

/**
 * 控件占位提示：没配 placeholder 时按“动作 + 业务名”给默认文案，不留一个无名的空框（2026-11-10 用户反馈）。
 * 文案与看板顶部参数带同源（`placeholderOfShape`）；日期类原生输入框不渲染 placeholder，调用方靠 label / title 兼容。
 */
function widgetPlaceholder(chartType: string, label: string, bound: boolean, optionCount = 1): string {
  if (!bound) return '未绑定看板参数，填了不会生效';
  if (chartType === 'widget_multi_select') return label ? `可多选 ${label}` : '可多选';
  // 没候选值的下拉 = 点开是空的，得说清去哪里补，不能只写“请选择”
  if (chartType === 'widget_select' && optionCount === 0) return '候选值未配置，请在属性面板的「候选值」里填写';
  return placeholderOfShape(shapeOfControl(chartType), label);
}

/**
 * 渲染失败的可读原因：优先 Error.message（图型分支抛的都是中文原因），兜底 String(e)。
 * 拿不到原因也要说一句事实，不能让人对着空白猜。
 */
function reasonOf(e: unknown): string {
  const msg = e instanceof Error ? e.message : String(e ?? '');
  return msg.trim() || '图表渲染失败（未给出原因）';
}

function DashboardChartInner({ chartType, data, config, style, loading, chartId, dashboardId, chartName, visual, draft = false, onDrill, motionAnimate, hideRefreshButton, labelMap }: Props) {
  const { t } = useTranslation('ui');
  const renderMode = useDashboardRenderMode();
  const hideRefresh = hideRefreshButton || renderMode === 'embed';
  // 依赖 theme(主题 id)而非 isDark: 同明暗主题切换(dark→tech)也需重建图表以读取新令牌色
  // 读**生效主题**而非用户保存的主题: Studio 等模式整页临时换肤时，图表明暗/令牌色必须跟页面一致
  const theme = useEffectiveTheme();
  const isDark = visual?.mode ? visual.mode === 'dark' : IS_DARK[theme];
  const refreshing = useDashboardStore(s => chartId != null && s.refreshingChartIds.has(chartId));
  // 整板服务端刷新（顶栏「刷新数据」）进行中：本板每张图的单独刷新按钮同步转起来。
  // 任务在服务端跑、浏览器不再逐图发请求，图面静止会让用户以为"点了没反应"——
  // 这里只展示状态（不发起任何查询），与单图刷新共用同一套 loading 视觉。
  const boardRefreshing = useDashboardStore(s => chartId != null && dashboardId != null && s.refreshingBoardIds.has(dashboardId));
  // 整板刷新逐图写库、页面轮询回报进度：本图已拿到本次结果就撤蒙层，
  // 图面随取随到；仅靠 boardRefreshing 会让每张图都被盖到整板跑完
  //（= "所有图表一起蹦出来"，2026-12-07 用户反馈）。
  const boardChartRefreshed = useDashboardStore(s => chartId != null && s.boardRefreshedIds.has(chartId));
  const isLoading = loading ?? (refreshing || (boardRefreshing && !boardChartRefreshed));
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<Chart | null>(null);
  const [dimensions, setDimensions] = useState({ width: 0, height: 0 });
  const [mapData, setMapData] = useState<any>(null);
  const [mapError, setMapError] = useState('');
  // 渲染失败必须可见：过去 G2 报错只进 console，画布就留一片空白（桑基图整幅没图就是这么藏的）
  const [renderError, setRenderError] = useState('');
  const [modalState, setModalState] = useState<{ pageId: number; params: Record<string, any> } | null>(null);
  const [page, setPage] = useState(1);

  const cfg = config || {};
  const widgetParams = useDashboardStore(s => s.paramValues);
  // 决策建议控件取参数走**下发时的同一份合并口径**（`{ ...paramValues, ...pageParamValues }`，
  // 与 store 里刷新取数处同源），不在控件里另起一套取值逻辑。
  const pageParamValues = useDashboardStore(s => s.pageParamValues);
  const dashWorkspaceId = useDashboardStore(s => s.currentWorkspaceId);

  // Serialize data/config to detect actual content changes (not just reference changes)
  const dataKey = chartDataKey(data);
  // 字段显示格式在进渲染面**之前**归一一次：轴标签、tooltip、图例、表值图单元格、下钻条件
  // 读的都是同一批行值，逐图型分支挂 labelFormatter 必然漏掉某一面（与"字模挂了没反应"
  // 同一类缺陷）。只按 dataKey 重算，内容没变不重复扫行。
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const view = useMemo(() => applyFieldFormats(data), [dataKey]);
  // 数值列类型归一（字符串数字 → number）：只在「一个 number 列都没有」时启用；
  // 归一事实必须显式告知用户（见渲染区提示条），不得静默兜底。
  const numeric = useMemo(
    () => coerceNumericColumns(view?.columns || [], view?.rows || []),
    [view],
  );
  const renderRows = numeric.rows;

  // Initialize date/date range default values before chart refresh
  useEffect(() => {
    if (draft || !cfg.paramKey) return;
    const store = useDashboardStore.getState();
    const current = store.paramValues[cfg.paramKey];

    // 时间区间：只有显式配了「默认选项」才预填。rangeMaxDays 是手选跨度上限，不是默认值
    // （历史缺陷：没配默认选项也按 rangeMaxDays/365 回填成“近一年”，用户以为数据只覆盖这段时间，
    //   而实际取数窗口由 SQL 自身口径决定 —— 控件显示与真实范围两回事，宁留空让人自己选）
    if (chartType === 'widget_daterange' && cfg.defaultPreset) {
      if (!current || (!current.start && !current.end)) {
        const window = resolvePreset(cfg.defaultPreset, new Date());
        if (!window) return; // 未知预设不回填，留空由用户自选
        // 本地时区格式化：原先用 toISOString() 取的是 UTC，在 UTC+8 晚间会算成前一天
        const granularity = effectiveGranularity(cfg.granularity, cfg.defaultPreset);
        store.setParamValue(cfg.paramKey, {
          start: formatTime(window.start, granularity), end: formatTime(window.end, granularity),
          preset: cfg.defaultPreset,
        });
      }
    } else if (chartType === 'widget_date' && cfg.defaultValue) {
      if (!current) {
        store.setParamValue(cfg.paramKey, cfg.defaultValue);
      }
    }
  }, [draft, chartType, cfg.paramKey, cfg.defaultPreset, cfg.granularity, cfg.defaultValue]); // eslint-disable-line react-hooks/exhaustive-deps

  // 真分页事实必须随首屏数据一起到。旧缓存（分页上线前写的 data_cache）没带 paging/total，
  // 拿它会“共 20 行”当成全量挂在几百万行的明细表上 —— 补一次首页取数。
  // 只在缓存确实陈旧时发（拿到 paging 后永不再发），不是每张图进看板都重查。
  useEffect(() => {
    if (!chartId || draft || chartType !== 'table_value') return;
    if (loading) return;
    // 三种"已知状态"都不必重查：按页取过（paging）、撞过线（truncated）、
    // 服务端声明本次即全量（unpaged，统计型数据集恒定走这条）。
    const bound = data.paging != null || data.truncated === true
      || data.unpaged === true || data.rows.length === 0;
    if (bound) return;
    useDashboardStore.getState().refreshSingleChart(chartId, {
      dashboardId, chartName, page_size: pageSizeOf(cfg), page_num: 1,
    });
  }, [chartId, dashboardId, draft]); // eslint-disable-line react-hooks/exhaustive-deps

  const normalizedLabelMap = useMemo(() => normalizeLabelMap(labelMap), [labelMap]);
  const configKey = JSON.stringify({ config: cfg, visual, labelMap: normalizedLabelMap });
  // 预设切换（包括从默认档换成有动画的档）要让图表重建一次才能吃到新 animate；
  // 序列化后比较，避免引用变化把没动的图表全重建一遍
  const motionAnimateKey = JSON.stringify(motionAnimate ?? null);

  const comboHtmlLegendOn = chartType === 'combo' && cfg?.htmlLegend === true && cfg?.legend !== false;

  // Measure container dimensions
  useEffect(() => {
    const measure = () => {
      if (containerRef.current) {
        const { clientWidth, clientHeight } = containerRef.current;
        if (clientWidth > 0 && clientHeight > 0) {
          setDimensions(previous => previous.width === clientWidth && previous.height === clientHeight ? previous : { width: clientWidth, height: clientHeight });
        }
      }
    };

    measure();
    const timer = setTimeout(measure, 50);

    let observer: ResizeObserver | null = null;
    if (containerRef.current && typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => measure());
      observer.observe(containerRef.current);
    }

    window.addEventListener('resize', measure);

    return () => {
      clearTimeout(timer);
      window.removeEventListener('resize', measure);
      if (observer) observer.disconnect();
    };
  }, [chartType, !!view.columns?.length, !!view.rows?.length, !!mapData, comboHtmlLegendOn]);

  // Fetch map data for map charts
  useEffect(() => {
    if (chartType !== 'china_map' && chartType !== 'world_map') {
      setMapData(null);
      setMapError('');
      return;
    }

    const mapType = chartType === 'china_map' ? 'china' : 'world';
    const url = MAP_URLS[mapType];

    setMapError('');
    fetch(url)
      .then(res => {
        if (!res.ok) throw new Error(`地图底图数据请求失败(HTTP ${res.status})`);
        return res.json();
      })
      .then(topoData => {
        const features = topojson.feature(topoData, topoData.objects.default || Object.values(topoData.objects)[0]);
        setMapData(features);
      })
      .catch(err => {
        // fail-loud:底图数据拉不到必须显式报错,不得静默卡在“加载中”
        console.error('Failed to load map data:', err);
        setMapError(String(err?.message || err));
      });
  }, [chartType]);

  // 显式配置 config.kpi 的大数字/文本展示走 HTML KPI 卡（主值 + 环比 + 副行说明，G2 两行版式装不下副行）
  const kpiDisplay = kpiConfigOf(cfg);
  const kpiViewActive = !!kpiDisplay && (chartType === 'big_number_trend' || chartType === 'text_display');
  // 纯 HTML/SVG 渲染的图型（HTML KPI、圆环、进度排行）：跳过 G2 挂载并销毁残留实例
  const htmlOnlyChart = kpiViewActive || chartType === 'donut' || chartType === 'progress_rank';

  // Build and render chart
  useEffect(() => {
    if (htmlOnlyChart) {
      if (chartRef.current) {
        chartRef.current.destroy();
        chartRef.current = null;
      }
      return;
    }
    if (!containerRef.current || dimensions.width === 0 || dimensions.height === 0) return;
    if (!view.columns?.length || !view.rows?.length) return;

    // For map charts, wait for map data
    if ((chartType === 'china_map' || chartType === 'world_map') && !mapData) return;

    // 布局组件在父级 useEffect 中应用主题类；下一帧再取 CSS 变量，避免读到旧主题。
    const frame = requestAnimationFrame(() => {
      if (!containerRef.current) return;
      // Destroy previous chart
      if (chartRef.current) {
        chartRef.current.destroy();
        chartRef.current = null;
      }

      try {
        // 动效只在显式给了预设时写进 spec（undefined 时原样返回），保证默认档零变化
        const spec = applyLabelMapToG2Spec(applyG2Animate(buildG2Spec(
          chartType, view.columns, renderRows, cfg, isDark,
          dimensions.width, dimensions.height, visual
        ), motionAnimate), normalizedLabelMap);
        setRenderError('');

        // Handle map charts
        if (chartType === 'china_map' || chartType === 'world_map') {
          const nameCol = cfg?.nameCol || view.columns.find(c => typeof renderRows[0]?.[c] === 'string') || view.columns[0];
          const valueCol = cfg?.valueCol || view.columns.find(c => typeof renderRows[0]?.[c] === 'number') || view.columns[1];

          // Prepare data as a map for quick lookup
          const dataMap: Record<string, number> = {};
          renderRows.forEach(r => {
            const name = String(r[nameCol]);
            const value = Number(r[valueCol]) || 0;
            dataMap[name] = value;
          });

          // Merge data into map features
          const featuresWithValues = mapData.features.map((f: any) => ({
            ...f,
            properties: {
              ...f.properties,
              value: dataMap[f.properties.name] || 0,
            },
          }));

          const chart = new Chart({
            container: containerRef.current,
            width: dimensions.width,
            height: dimensions.height,
            autoFit: false,
          });

          chart.options({
            type: 'geoView',
            theme: spec.theme,
            children: [
              {
                type: 'geoPath',
                data: { type: 'FeatureCollection', features: featuresWithValues },
                encode: {
                  color: 'value',
                },
                scale: {
                  color: {
                    range: cfg.colorScheme?.length ? cfg.colorScheme : visual?.palette?.length ? visual.palette : readChartPalette(isDark),
                    unknown: visual?.viewBg || readToken('--muted', '#f0f0f0'),
                  },
                },
                style: {
                  stroke: visual?.viewBg || readToken('--card', '#fff'),
                  lineWidth: 0.5,
                },
                tooltip: {
                  title: 'name',
                  items: [{ field: 'value', name: '数值' }],
                },
                // geoView 的 animate 是 mark 级的（落在 geoPath 子节点上），根层写了不吃；
                // 不给它另开一套「地图不带动效」的例外，否则预设在这两类图上就是静默失效
                ...(motionAnimate !== undefined ? { animate: motionAnimate } : {}),
              },
            ],
          });

          const renderedMap = chart.render() as any;
          if (renderedMap && typeof renderedMap.catch === 'function') renderedMap.catch((e: any) => setRenderError(reasonOf(e)));
          chartRef.current = chart;
        } else {
          const chart = new Chart({
            container: containerRef.current,
            width: dimensions.width,
            height: dimensions.height,
            autoFit: false,
          });

          chart.options(spec);
          // G2 v5 的 render 是异步的：布局/转换报错走不到下面的 catch，不接住就是静默空白。
          // 拿不到 thenable（旧版本/测试替身返回 undefined）时不能假设有 .catch
          const rendered = chart.render() as any;
          if (rendered && typeof rendered.catch === 'function') rendered.catch((e: any) => setRenderError(reasonOf(e)));
          // 图上下钻:点击图形元素回传该行数据(G2 v5 element:click,datum 在 event.data.data)。
          // datum 可能是数组(整条线/面积对应多个 datum)——原样透传,不在这里猜「点的是哪一条」。
          if (onDrill) {
            chart.on('element:click', (e: any) => {
              const datum = e?.data?.data;
              if (datum && typeof datum === 'object') onDrill(datum);
            });
          }
          chartRef.current = chart;
        }
      } catch (e) {
        console.error('Chart render error:', e);
        setRenderError(reasonOf(e));
      }
    });

    return () => {
      cancelAnimationFrame(frame);
      if (chartRef.current) {
        chartRef.current.destroy();
        chartRef.current = null;
      }
    };
  }, [chartType, dataKey, configKey, dimensions.width, dimensions.height, mapData, theme, motionAnimateKey, htmlOnlyChart]); // eslint-disable-line react-hooks/exhaustive-deps

  // 时间动画图表(竞速条形图/时序播放) — 独立播放器组件,G2 实例常驻 + changeData 过渡动画
  const ANIMATED_TYPES = ['bar_race', 'timeline_play'];
  if (ANIMATED_TYPES.includes(chartType)) {
    return <AnimatedTimeChart chartType={chartType as 'bar_race' | 'timeline_play'} data={data} config={cfg} style={style} />;
  }

  // 决策建议控件（widget_decision）：不是表单控件也不画 G2，只展示服务端引擎算好的
  // 结论（计划 §四出口 4）。样式由 buildG2Spec 的同名分支解析一次，这里只消费结果；
  // 看板筛选只把参数原值 + 绑定清单交给服务端（翻译唯一在 semantics.param_plan）。
  if (chartType === 'widget_decision') {
    const spec: any = buildG2Spec(chartType, [], [], cfg, isDark,
      dimensions.width || 360, dimensions.height || 220, visual);
    return (
      <DecisionWidget
        chrome={spec?._chrome || {}}
        treeKey={String(cfg.treeKey || '')}
        paramBindings={Array.isArray(cfg.paramBindings) ? cfg.paramBindings : []}
        params={{ ...widgetParams, ...pageParamValues }}
        workspaceId={Number(cfg.workspaceId ?? dashWorkspaceId ?? 0)}
        draft={draft}
      />
    );
  }

  // Widget rendering — compact form controls, not G2 charts (buttons handled separately below)
  const WIDGET_TYPES = ['widget_label', 'widget_text', 'widget_number', 'widget_date', 'widget_daterange', 'widget_select', 'widget_multi_select'];
  if (WIDGET_TYPES.includes(chartType)) {
    const paramKey = cfg?.paramKey || '';
    const bound = !!paramKey;
    /*
     * 业务名优先级：本图显式 label > 看板参数定义里的 label > 参数键本身。
     * 没绑参数的控件不假装能用（否则是个“填了什么都不发生”的空框）：
     * 能用 placeholder 说清的（文本/数字/单选下拉）不改动布局；
     * 原生日期框与多选框不渲染 placeholder，才补一个可见 label（静态文本标签无绑定概念，不参与）。
     */
    const isInputWidget = chartType !== 'widget_label';
    const needsUnboundLabel = !bound && isInputWidget
      && ['widget_date', 'widget_daterange', 'widget_multi_select'].includes(chartType);
    const label = (cfg?.label || '').trim() || declaredParamLabel(dashboardId, paramKey) || paramKey
      || (needsUnboundLabel ? '未绑定参数' : '');
    const placeholder = cfg?.placeholder || (isInputWidget
      ? widgetPlaceholder(chartType, label, bound, ((cfg?.options || []) as unknown[]).length) : '');
    const defaultValue = cfg?.defaultValue ?? '';
    const labelPosition = cfg?.labelPosition || 'left';
    const showLabel = cfg?.showLabel !== false;
    const options: { label: string; value: string }[] = cfg?.options || [];
    const ws = cfg?.widgetStyle || {};

    const paramValues = widgetParams;
    const setParamValue = useDashboardStore.getState().setParamValue;
    const currentValue = paramValues[paramKey] ?? defaultValue;

    const handleChange = (val: any) => {
      // 编辑态的拦截由卡片层 inert 承担（见 DashboardChartCard），此处不再把用户输入静默丢弃
      if (paramKey) setParamValue(paramKey, val);
      // Bind filter value to page param(s) if bind_param is configured
      const bindParam = cfg?.bind_param;
      if (bindParam && typeof bindParam === 'string' && bindParam.trim()) {
        const setPageParamValue = useDashboardStore.getState().setPageParamValue;
        if (chartType === 'widget_daterange' && val && typeof val === 'object') {
          // dateRange: bind_param is comma-separated, e.g. "date_start,date_end"
          const parts = bindParam.split(',').map((s: string) => s.trim()).filter(Boolean);
          if (parts.length >= 1) setPageParamValue(parts[0], val.start || '');
          if (parts.length >= 2) setPageParamValue(parts[1], val.end || '');
        } else {
          // select, multi_select, text, number: single param name
          setPageParamValue(bindParam.trim(), val ?? '');
        }
      }
    };

    const isHorizontal = labelPosition === 'left' && showLabel;
    const hasLabel = showLabel && label && chartType !== 'widget_label';
    // 光标按控件语义分派：下拉开 pointer、标签无操作，不再一律 text
    const cursor: React.CSSProperties['cursor'] = chartType === 'widget_label' ? 'default'
      : chartType === 'widget_select' || chartType === 'widget_multi_select' ? 'pointer' : 'text';

    // 「控件高」旋钮必须真实消费（否则字模/面板存了不生效）：
    // 无标签时控件就是卡片本身，inset:0 + 固定高 + margin:auto 0 居中；有标签时高落在内层表单元素上。
    const controlHeight = typeof ws.height === 'number' && ws.height > 0 ? ws.height : undefined;

    // Merged style: container + input, applied directly to the element (no wrapper div)
    const directStyle: React.CSSProperties = {
      display: 'flex',
      flexDirection: isHorizontal ? 'row' : 'column',
      alignItems: isHorizontal ? 'center' : 'stretch',
      justifyContent: 'center',
      // 允许换行 + 可收缩：居中布局下内容超宽会向两侧溢出（卡片两端文字被同时切掉），
      // 所以必须先让它收缩、再换行，而不是靠外层裁切。
      flexWrap: 'wrap', minWidth: 0,
      gap: ws.gap ?? (hasLabel ? 6 : 4),
      position: 'absolute', inset: 0,
      padding: ws.padding ?? (hasLabel ? '4px 8px' : '4px'),
      fontSize: ws.fontSize ?? 14,
      lineHeight: ws.lineHeight,
      fontWeight: ws.fontWeight,
      color: ws.textColor || 'inherit',
      boxSizing: 'border-box',
      borderRadius: ws.borderRadius ?? 6,
      border: `${ws.borderWidth ?? 1}px ${ws.borderStyle || 'solid'} ${ws.borderColor || (isDark ? '#475569' : '#cbd5e1')}`,
      background: ws.backgroundColor || visual?.viewBg || (isDark ? '#0f172a' : '#ffffff'),
      colorScheme: isDark ? 'dark' : 'light',
      outline: 'none',
      cursor,
      ...(controlHeight && !hasLabel ? { height: controlHeight, margin: 'auto 0' } : {}),
    };
    // 内层表单元素与外层共用一份样式源：圆角/内边距/行高/控件高必须跟随 ws.*，否则字模与覆盖「存了不生效」
    const innerFieldStyle: React.CSSProperties = {
      flex: '1 1 auto', minHeight: 0, minWidth: 0, width: '100%',
      fontSize: 'inherit', lineHeight: 'inherit', fontWeight: 'inherit',
      fontFamily: 'inherit',
      borderRadius: ws.borderRadius ?? 6,
      padding: ws.padding ?? '4px 8px',
      border: 'none', background: 'transparent', outline: 'none', color: 'inherit',
      cursor: 'inherit', boxSizing: 'border-box',
      ...(controlHeight ? { height: controlHeight, maxHeight: '100%' } : {}),
    };

    // 需要自己画外框的控件（日期/多选）：有标签时主题色必须落在内层元素上，
    // 否则 label 模式下背景/文字色回到 transparent，字模与主题包挂了没效果
    const fieldChrome: React.CSSProperties = {
      borderRadius: ws.borderRadius ?? 6,
      border: `1px solid ${isDark ? 'rgba(255,255,255,0.15)' : 'hsl(var(--input))'}`,
      background: ws.backgroundColor || visual?.viewBg || (isDark ? '#1e293b' : '#ffffff'),
      padding: ws.padding ?? '4px 8px',
      color: ws.textColor || visual?.textColor || (isDark ? '#e2e8f0' : '#111827'),
      colorScheme: isDark ? 'dark' : 'light',
    };

    const labelEl = hasLabel ? (
      <Label style={{
        fontSize: 'inherit', fontWeight: 500, color: ws.textColor || visual?.subTextColor || (isDark ? '#cbd5e1' : '#475569'),
        whiteSpace: 'nowrap', flexShrink: 0, maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis',
        ...(ws.labelWidth ? { width: ws.labelWidth, flexBasis: ws.labelWidth, textAlign: ws.horizontalAlign === 'flex-start' ? 'left' : ws.horizontalAlign === 'flex-end' ? 'right' : 'left' } : {}),
      }}>
        {label}
      </Label>
    ) : null;

    // widget_label — static text, direct <span>
    if (chartType === 'widget_label') {
      return (
        <div style={{
          display: 'flex', alignItems: 'center',
          justifyContent: ws.horizontalAlign || 'center',
          position: 'absolute', inset: 0,
          overflow: 'hidden',
          padding: ws.padding ?? '4px 8px',
          fontSize: ws.fontSize ?? 14,
          fontWeight: ws.fontWeight || 500,
          color: ws.textColor || visual?.textColor || (isDark ? '#e2e8f0' : '#111827'),
          lineHeight: ws.lineHeight ?? 1.4, wordBreak: 'break-word',
          boxSizing: 'border-box',
        }}>
          {cfg?.content || cfg?.label || label || '文本标签'}
        </div>
      );
    }

    // widget_daterange — two inputs + separator, needs minimal wrapper
    if (chartType === 'widget_daterange') {
      const rangeMaxDays = cfg?.rangeMaxDays || 365; // default 1 year
      const rangeHint = placeholder || undefined;
      const startDate = typeof currentValue?.start === 'string' ? currentValue.start : '';
      const endDate = typeof currentValue?.end === 'string' ? currentValue.end : '';
      const presets = enabledPresets(cfg?.presets);
      // 当前预设从值里读（刷新后仍在）；没带 preset 字段的历史值归为自由选择
      const selectedPreset: string = currentValue?.preset || CUSTOM_PRESET;
      const granularity: TimeGranularity = effectiveGranularity(cfg?.granularity, selectedPreset);
      // 自算的 min/max 用本地时区字符串，不再走 toISOString()（UTC 会偏一天）
      const endMax = startDate ? maxEndFor(startDate, rangeMaxDays) : '';
      const inputValue = (v: string) => toInputValue(v, granularity);
      // 边界值必须转成输入框自己的格式（datetime-local 用 T 分隔），否则浏览器比较会失真
      const startBoundary = inputValue(startDate);
      const endBoundary = inputValue(endDate);
      const endMaxBoundary = endMax ? inputValue(endMax) : '';
      const commit = (patch: Record<string, unknown>) => handleChange({ ...currentValue, ...patch });

      // 一个控件，而不是三个盒子：卡片只做排版（透明、无描边、无内边距），
      // 描边/底色/圆角/内边距/控件高全部落在字段组上 —— 字模 ws_daterange_* 的旋钮由此作用在
      // “看得见的那一层”，而不是三个小框各描一遍边（ui-vis-library-style §2）。
      const shellStyle: React.CSSProperties = {
        ...directStyle, border: 'none', background: 'transparent', padding: 0,
        gap: ws.gap ?? (hasLabel ? 6 : 0),
      };
      const groupStyle = {
        display: 'flex', alignItems: 'center', alignContent: 'center', flexWrap: 'wrap',
        flex: '1 1 12rem', minWidth: 0, maxWidth: '100%', boxSizing: 'border-box',
        // 不给 input 写高度：换行后每行占满容器会垂直溢出（见交互回归用例）
        minHeight: controlHeight ?? 30,
        ...(controlHeight ? { height: controlHeight } : {}),
        borderRadius: ws.borderRadius ?? 6,
        borderWidth: ws.borderWidth ?? 1, borderStyle: 'solid',
        // 边框色走 CSS 变量：focus 环要能覆盖它（inline 颜色 class 压不住）
        '--dh-dr-border': ws.borderColor || (isDark ? 'rgba(255,255,255,0.15)' : 'hsl(var(--input))'),
        background: ws.backgroundColor || visual?.viewBg || (isDark ? '#1e293b' : '#ffffff'),
        color: ws.textColor || visual?.textColor || (isDark ? '#e2e8f0' : '#111827'),
        padding: ws.padding ?? '0 8px',
        gap: ws.gap ?? 4, rowGap: 2,
        fontSize: 'inherit', fontFamily: 'inherit', lineHeight: 'inherit', fontWeight: 'inherit',
      } as React.CSSProperties;
      // 字段自身不再描边（组给）；文字色靠继承，input 上**不写 inline color** ——
      // 否则 globals.css 的「空值时分段透明」压不过 inline，那行「年/月/日」噪音还在
      // 字段是 flex 项（min-width:0 + 裁剪）：原生日期框的内在最小宽压不下去时，
      // 裁掉的是日期文字，而不是把快捷项挤到第二行把控件撑成两截
      const fieldStyle: React.CSSProperties = {
        position: 'relative', display: 'flex', alignItems: 'center',
        flex: '1 1 6.5rem', minWidth: 0, maxWidth: '100%', overflow: 'hidden',
      };
      const inputStyle: React.CSSProperties = {
        width: '100%', minWidth: 0,
        borderWidth: 0, borderStyle: 'none', background: 'transparent', outline: 'none', padding: 0,
        fontSize: 'inherit', fontFamily: 'inherit', lineHeight: 'inherit', fontWeight: 'inherit',
        fontVariantNumeric: 'tabular-nums',
      };
      const divider = isDark ? 'rgba(255,255,255,0.14)' : 'hsl(var(--border))';
      // 快捷项排在两个端点之后，只留一条分隔线（不再是第三个独立白框）；
      // 宽度不够时换行被挤掉的是快捷项，而不是结束日期
      const presetStyle: React.CSSProperties = {
        flex: '0 1 auto', minWidth: 0, maxWidth: '9.5rem',
        borderWidth: 0, borderLeftStyle: 'solid', borderLeftWidth: 1, borderLeftColor: divider,
        borderRadius: 0,
        background: 'transparent', outline: 'none', color: 'inherit', cursor: 'pointer',
        fontSize: 'inherit', fontFamily: 'inherit', lineHeight: 'inherit', fontWeight: 'inherit',
        paddingLeft: 8, paddingRight: 18,
        whiteSpace: 'nowrap', textOverflow: 'ellipsis', overflow: 'hidden',
      };
      const hints = granularity === 'datetime' ? ['开始时间', '结束时间'] : ['开始日期', '结束日期'];

      return (
        <div onClick={e => e.stopPropagation()} style={shellStyle}>
          {labelEl}
          <div className="dh-daterange-group" style={groupStyle}>
            <span className={`dh-daterange-field${startBoundary ? '' : ' is-empty'}`} style={fieldStyle}>
              <input type={granularity === 'datetime' ? 'datetime-local' : 'date'}
                aria-label={`${label || '时间区间'}开始`} title={rangeHint}
                value={startBoundary} max={endBoundary || undefined}
                onChange={e => commit({ preset: CUSTOM_PRESET, start: fromInputValue(e.target.value, granularity) })}
                style={inputStyle} />
              {!startBoundary && <span className="dh-daterange-hint">{hints[0]}</span>}
            </span>
            <span className="dh-daterange-sep" style={{
              flexShrink: 0, fontSize: '0.85em',
              color: isDark ? 'rgba(226,232,240,0.5)' : 'hsl(var(--muted-foreground))',
            }}>~</span>
            <span className={`dh-daterange-field${endBoundary ? '' : ' is-empty'}`} style={fieldStyle}>
              <input type={granularity === 'datetime' ? 'datetime-local' : 'date'}
                aria-label={`${label || '时间区间'}结束`}
                value={endBoundary} min={startBoundary || undefined} max={endMaxBoundary || undefined}
                title={endMaxBoundary ? `可选区间最长 ${rangeMaxDays} 天` : undefined}
                onChange={e => commit({ preset: CUSTOM_PRESET, end: fromInputValue(e.target.value, granularity) })}
                style={inputStyle} />
              {!endBoundary && <span className="dh-daterange-hint">{hints[1]}</span>}
            </span>
            {presets.length > 0 && <select className="dh-daterange-preset"
              aria-label={`${label || '时间区间'}快捷选项`}
              value={presets.some(p => p.key === selectedPreset) ? selectedPreset : CUSTOM_PRESET}
              onChange={e => {
                const key = e.target.value;
                if (key === CUSTOM_PRESET) { commit({ preset: CUSTOM_PRESET }); return; }
                const window = resolvePreset(key);
                if (!window) { commit({ preset: CUSTOM_PRESET }); return; }
                const next: TimeGranularity = effectiveGranularity(cfg?.granularity, key);
                commit({ preset: key, start: formatTime(window.start, next), end: formatTime(window.end, next) });
              }}
              style={presetStyle}>
              {presets.map(p => <option key={p.key} value={p.key}>{presetLabel(p)}</option>)}
              <option value={CUSTOM_PRESET}>{t("k_a466412e0a")}</option>
            </select>}
          </div>
        </div>
      );
    }

    // Single-element widgets — no wrapper div, label is inline
    const commonProps = {
      onClick: (e: React.MouseEvent) => e.stopPropagation(),
      onMouseDown: (e: React.MouseEvent) => e.stopPropagation(),
    };

    if (chartType === 'widget_text') {
      if (!hasLabel) return <input type="text" {...commonProps} value={currentValue || ''} onChange={e => handleChange(e.target.value)} placeholder={placeholder} style={directStyle} />;
      return <div {...commonProps} style={directStyle}>{labelEl}<input type="text" value={currentValue || ''} onChange={e => handleChange(e.target.value)} placeholder={placeholder} style={innerFieldStyle} /></div>;
    }

    if (chartType === 'widget_number') {
      if (!hasLabel) return <input type="number" {...commonProps} value={currentValue ?? ''} onChange={e => handleChange(e.target.value)} placeholder={placeholder} min={cfg?.min} max={cfg?.max} step={cfg?.step || 1} style={directStyle} />;
      return <div {...commonProps} style={directStyle}>{labelEl}<input type="number" value={currentValue ?? ''} onChange={e => handleChange(e.target.value)} placeholder={placeholder} min={cfg?.min} max={cfg?.max} step={cfg?.step || 1} style={innerFieldStyle} /></div>;
    }

    if (chartType === 'widget_date') {
      const dateProps = { onClick: (e: React.MouseEvent) => e.stopPropagation(), title: placeholder || undefined };
      const dateInnerStyle: React.CSSProperties = { ...innerFieldStyle, ...fieldChrome };
      if (!hasLabel) return <input type="date" {...dateProps} value={currentValue || ''} onChange={e => handleChange(e.target.value)} style={directStyle} />;
      return <div {...dateProps} style={directStyle}>{labelEl}<input type="date" value={currentValue || ''} onChange={e => handleChange(e.target.value)} style={dateInnerStyle} /></div>;
    }

    if (chartType === 'widget_select') {
      if (!hasLabel) return <select {...commonProps} value={currentValue || ''} onChange={e => handleChange(e.target.value || undefined)} style={{ ...directStyle, cursor: 'pointer' }}>
        <option value="">{placeholder || '请选择'}</option>
        {options.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
      </select>;
      return <div {...commonProps} style={directStyle}>{labelEl}<select value={currentValue || ''} onChange={e => handleChange(e.target.value || undefined)} style={{ ...innerFieldStyle, cursor: 'pointer' }}>
        <option value="">{placeholder || '请选择'}</option>
        {options.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
      </select></div>;
    }

    // 多选框高度不再写死 60：由「控件高」旋钮接管，使小尺寸控件可以真正缩小
    if (chartType === 'widget_multi_select') {
      if (!hasLabel) return <select multiple {...commonProps} value={Array.isArray(currentValue) ? currentValue : []} onChange={e => handleChange(Array.from(e.target.selectedOptions, o => o.value))} title={placeholder || undefined} style={{ ...directStyle, cursor: 'pointer', minHeight: ws.height ?? 60 }}>
        {options.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
      </select>;
      return <div {...commonProps} style={directStyle}>{labelEl}<select multiple value={Array.isArray(currentValue) ? currentValue : []} onChange={e => handleChange(Array.from(e.target.selectedOptions, o => o.value))} title={placeholder || undefined} style={{ ...innerFieldStyle, ...fieldChrome, cursor: 'pointer', minHeight: ws.height ?? 60 }}>
        {options.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
      </select></div>;
    }
  }

  // Button widgets — search, reset, export
  const BUTTON_WIDGET_TYPES = ['widget_search', 'widget_reset', 'widget_export'];
  if (BUTTON_WIDGET_TYPES.includes(chartType)) {
    const label = cfg?.label || (chartType === 'widget_search' ? '搜索' : chartType === 'widget_reset' ? '重置' : '导出');
    // 导出必须配显式目标图表：不再静默回退“第一个非控件图表”（导出错数据比不导出危害更大）
    const targetChartId = typeof cfg?.targetChartId === 'number' && cfg.targetChartId > 0 ? cfg.targetChartId : 0;
    const exportNoTarget = chartType === 'widget_export' && !targetChartId;

    const handleClick = (e: React.MouseEvent) => {
      e.stopPropagation();
      e.preventDefault();
      // 编辑态的拦截由卡片层 inert 承担（见 DashboardChartCard），试运行时必须真实响应
      if (chartType === 'widget_search') {
        // 查询按钮必须真实重查询：按所属看板 id 逐图 POST（缺上下文时 store 会显式报错）
        useDashboardStore.getState().refreshCharts(dashboardId);
      } else if (chartType === 'widget_reset') {
        // 与顶栏「重置」共用 store 的一份口径：两个命名空间一起恢复默认值后重查。
        // 旧实现只清 paramValues，而下发时 `{...paramValues, ...pageParamValues}` 会把
        // 控件 bind_param 写的同名键覆盖回来 → 按了“重置”取数仍按旧区间（空承诺）。
        void useDashboardStore.getState().resetParams(dashboardId);
      } else if (chartType === 'widget_export') {
        if (exportNoTarget) { toast.error('请先在属性面板选择要导出的图表'); return; }
        const store = useDashboardStore.getState();
        const dashboard = store.dashboards.find(d => d.id === store.currentId);
        const targetChart = dashboard?.charts.find(c => c.id === targetChartId);
        if (!targetChart) { toast.error(`要导出的图表（id ${targetChartId}）已不在当前看板，请重新选择`); return; }
        // 实时取数覆盖层优先（与图面渲染同源）：参数栏/控件上的临时查询不写看板缓存，
        // 只看 data_cache 会把用户刚查的结果当成“没数据/旧数据”导出
        const raw = store.chartCache[targetChartId] || targetChart.data_cache;
        if (!raw) { toast.error(`「${targetChart.name}」暂无数据，请先刷新后重试`); return; }
        try {
          const { columns, rows } = JSON.parse(raw);
          const csv = [columns.join(','), ...rows.map((r: any) => columns.map((c: string) => String(r[c] ?? '')).join(','))].join('\n');
          const blob = new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8;' });
          const url = URL.createObjectURL(blob);
          const a = document.createElement('a');
          a.href = url; a.download = `${targetChart.name || 'export'}.csv`; a.click();
          URL.revokeObjectURL(url);
        } catch (error) {
          toast.error(`导出失败：${error instanceof Error ? error.message : '数据格式无法解析'}`);
        }
      }
    };

    const isPrimary = chartType === 'widget_search';
    const ws = cfg?.widgetStyle || {};
    const btnTextColor = ws.textColor || (isPrimary ? 'hsl(var(--primary-foreground))' : 'inherit');
    const btnBgColor = ws.backgroundColor || (isPrimary ? 'hsl(var(--primary))' : 'hsl(var(--background))');
    const btnBorderColor = ws.borderColor || 'hsl(var(--input))';

    return (
      <button
        type="button"
        onClick={handleClick}
        disabled={exportNoTarget}
        title={exportNoTarget ? '请先在属性面板选择要导出的图表' : undefined}
        onMouseDown={e => { e.stopPropagation(); if (!exportNoTarget) (e.currentTarget as HTMLElement).style.transform = 'scale(0.95)'; }}
        onMouseUp={e => { (e.currentTarget as HTMLElement).style.transform = 'scale(1)'; }}
        onMouseLeave={e => { (e.currentTarget as HTMLElement).style.transform = 'scale(1)'; }}
        style={{
          display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
          position: 'absolute', inset: 0,
          fontSize: 'inherit',
          lineHeight: ws.lineHeight,
          borderRadius: ws.borderRadius ?? 6,
          fontWeight: ws.fontWeight,
          border: `${ws.borderWidth ?? 1}px ${ws.borderStyle || 'solid'} ${btnBorderColor}`,
          background: btnBgColor,
          color: btnTextColor,
          padding: ws.padding ?? '4px 8px',
          gap: ws.gap ?? 6,
          cursor: 'pointer',
          transition: 'transform 0.15s ease',
          boxSizing: 'border-box',
          // 按钮同样吃「控件高」旋钮：高给定时在卡片内居中，不拉满整张卡
          ...(ws.height > 0 ? { height: ws.height, margin: 'auto 0' } : {}),
          ...(exportNoTarget ? { opacity: 0.5, cursor: 'not-allowed' } : {}),
        }}
      >
        {chartType === 'widget_search' && <Search style={{ width: '1.2em', height: '1.2em' }} />}
        {chartType === 'widget_reset' && <RotateCcw style={{ width: '1.2em', height: '1.2em' }} />}
        {chartType === 'widget_export' && <Download style={{ width: '1.2em', height: '1.2em' }} />}
        {label}
      </button>
    );
  }

  if (!view.columns?.length || !view.rows?.length) {
    // 空态也必须是 chart-cell 容器：刷新按钮的 hover 显隐（.chart-cell:hover）与
    // absolute 定位都挂在这个类上，裸文本会让按钮永远选不到（历史缺陷）。
    const emptyIsWidget = chartType.startsWith('widget_');
    return (
      <div
        className="chart-cell"
        style={{ position: 'absolute', inset: 0, overflow: 'hidden', ...style }}
      >
        <div style={cfg?.emptyDashed === true
          ? { display: 'flex', alignItems: 'flex-start', justifyContent: 'center', position: 'absolute', inset: 0 }
          : { display: 'flex', alignItems: 'center', justifyContent: 'center', position: 'absolute', inset: 0, color: '#999' }}>
          {cfg?.emptyDashed === true ? (
            <div data-testid="empty-dashed" style={{
              width: '100%', borderWidth: 1, borderStyle: 'dashed', borderColor: 'hsl(var(--border))', borderRadius: 8,
              padding: 24, textAlign: 'center', fontSize: 14, lineHeight: '20px',
              color: visual?.subTextColor || 'hsl(var(--muted-foreground))',
            }}>{cfg?.emptyText || '暂无数据'}</div>
          ) : (cfg?.emptyText || '暂无数据')}
        </div>
        {chartId != null && !emptyIsWidget && !hideRefresh && (
          <button
            className={`chart-refresh-btn${isLoading ? ' is-active' : ''}`}
            onClick={(e) => {
              e.stopPropagation();
              useDashboardStore.getState().refreshSingleChart(chartId, { dashboardId, chartName });
            }}
            title={t("k_a6ce897c8e")}
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"
              style={isLoading ? { animation: 'spin 1s linear infinite' } : undefined}>
              <path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />
              <path d="M3 3v5h5" />
              <path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16" />
              <path d="M16 16h5v5" />
            </svg>
          </button>
        )}
        {isLoading && (
          <div style={{
            position: 'absolute', inset: 0, zIndex: 10,
            display: 'flex', alignItems: 'center', justifyContent: 'center',
            background: isDark ? 'rgba(0,0,0,0.4)' : 'rgba(255,255,255,0.6)',
            borderRadius: 'inherit',
            backdropFilter: 'blur(2px)',
          }}>
            <svg width="32" height="32" viewBox="0 0 24 24" fill="none" style={{ animation: 'spin 1s linear infinite' }}>
              <circle cx="12" cy="12" r="10" stroke={isDark ? 'rgba(255,255,255,0.2)' : 'rgba(0,0,0,0.1)'} strokeWidth="3" />
              <path d="M12 2a10 10 0 0 1 10 10" stroke="hsl(var(--primary))" strokeWidth="3" strokeLinecap="round" />
            </svg>
          </div>
        )}
      </div>
    );
  }

  // KPI 卡片（显式 config.kpi）：主值 + 单位、环比行（deltaField）、副行说明（captionTemplate / caption）
  if (kpiViewActive && kpiDisplay) {
    const model = kpiCardModel(renderRows, kpiDisplay, cfg.yCol || cfg.valCol || '');
    const valueColor = cfg.valueColor || visual?.textColor || 'inherit';
    const subColor = cfg.kpiCaptionColor || cfg.labelColor || visual?.subTextColor || 'hsl(var(--muted-foreground))';
    const kpiAlign = cfg.kpiAlign === 'center' || cfg.kpiAlign === 'flex-end' ? cfg.kpiAlign : 'flex-start';
    const kpiTextAlign = kpiAlign === 'center' ? 'center' : kpiAlign === 'flex-end' ? 'right' : 'left';
    const deltaColor = cfg.kpiDeltaColor !== undefined
      ? (cfg.kpiDeltaColor === 'muted' ? subColor : cfg.kpiDeltaColor)
      : (model.deltaUp === null ? subColor : model.deltaUp ? 'hsl(var(--chart-2))' : 'hsl(var(--destructive))');
    // kpiDeltaStyle='arrow' 显式启用图标版式（图标 + 半粗数值 + 说明）；默认 text 保持存量 ↑/↓ 文本版式
    const arrowDelta = cfg.kpiDeltaStyle === 'arrow';
    const baseSize = Number(cfg.valueFontSize) > 0 ? Number(cfg.valueFontSize) : (model.hasCaption || model.hasDelta ? 32 : 38);
    const subMarginTop = cfg.kpiSubMarginTop !== undefined ? Number(cfg.kpiSubMarginTop)
      : (cfg.kpiGap !== undefined ? Number(cfg.kpiGap) : 6);
    const labelFontSize = Number(cfg.kpiLabelFontSize) > 0 ? Number(cfg.kpiLabelFontSize) : 12;
    const subFontSize = Number(cfg.kpiSubFontSize) > 0 ? Number(cfg.kpiSubFontSize) : 12;
    const subLineHeight = `${Math.round(subFontSize * 4 / 3)}px`;
    // valueLineHeight 支持 px 数值（如 36 / 60 → '36px' / '60px'，避免数字被 CSS 当成行高倍数）与无单位倍数（如 1 / 1.2）
    const valueLineHeight = (() => {
      const raw = cfg.valueLineHeight;
      if (raw === undefined || raw === null || raw === '') return 1.15;
      const n = Number(raw);
      if (Number.isFinite(n)) return n > 4 ? `${n}px` : n;
      return String(raw);
    })();
    return (
      <div className="chart-cell" data-testid="kpi-card" style={{
        position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column',
        justifyContent: cfg.kpiJustify || 'center', alignItems: kpiAlign,
        gap: 0,
        padding: cfg.cardPadding !== undefined && cfg.cardPadding !== '' ? 0 : '12px 16px', overflow: 'hidden', color: valueColor, ...style,
      }}>
        {isLoading && (
          <div style={{
            position: 'absolute', inset: 0, zIndex: 10,
            display: 'flex', alignItems: 'center', justifyContent: 'center',
            background: isDark ? 'rgba(0,0,0,0.4)' : 'rgba(255,255,255,0.6)', backdropFilter: 'blur(2px)',
          }}>
            <svg width="32" height="32" viewBox="0 0 24 24" fill="none" style={{ animation: 'spin 1s linear infinite' }}>
              <circle cx="12" cy="12" r="10" stroke={isDark ? 'rgba(255,255,255,0.2)' : 'rgba(0,0,0,0.1)'} strokeWidth="3" />
              <path d="M12 2a10 10 0 0 1 10 10" stroke="hsl(var(--primary))" strokeWidth="3" strokeLinecap="round" />
            </svg>
          </div>
        )}
        {cfg.kpiShowLabel === true && (
          <div data-testid="kpi-label" style={{
            fontSize: labelFontSize, fontWeight: 500,
            lineHeight: labelFontSize === 14 ? '20px' : `${Math.round(labelFontSize * 4 / 3)}px`,
            color: cfg.kpiLabelColor || cfg.labelColor || subColor,
            textAlign: kpiTextAlign,
            maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
          }}>{cfg.kpiLabel || chartName || ''}</div>
        )}
        <div style={{
          width: '100%', display: 'flex', flexDirection: 'column', alignItems: kpiAlign, textAlign: kpiTextAlign,
          marginTop: cfg.kpiValueOffset !== undefined ? Number(cfg.kpiValueOffset) : (cfg.kpiShowLabel === true ? subMarginTop : 0),
        }}>
          <div style={{
            fontSize: baseSize, fontWeight: cfg.valueFontWeight || 700,
            fontFamily: fontFamilyValue(cfg.valueFontFamily),
            fontVariantNumeric: 'tabular-nums',
            lineHeight: valueLineHeight,
            whiteSpace: 'nowrap', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis',
          }}>
            <span data-testid="kpi-value">{model.valueText}</span>
            {model.unit && <span style={{ fontSize: Math.max(13, Math.round(baseSize * 0.45)), fontWeight: 500, marginLeft: 4 }}>{model.unit}</span>}
          </div>
          {model.hasDelta && (arrowDelta ? (
            <div data-testid="kpi-delta" style={{
              marginTop: subMarginTop,
              fontSize: subFontSize, lineHeight: (() => {
                const raw = cfg.kpiDeltaLineHeight;
                if (raw === undefined || raw === null || raw === '') return subLineHeight;
                const n = Number(raw);
                return Number.isFinite(n) && n > 0 ? `${n}px` : String(raw);
              })(), color: deltaColor,
              display: 'flex', alignItems: 'center',
              whiteSpace: 'nowrap', maxWidth: '100%', overflow: 'hidden',
            }}>
              {model.deltaUp === true && <ArrowUpRight size={14} style={{ flexShrink: 0, marginRight: 4 }} />}
              {model.deltaUp === false && <ArrowDownRight size={14} style={{ flexShrink: 0, marginRight: 4 }} />}
              <span style={{ fontWeight: 600 }}>{model.deltaValueText}</span>
              {model.deltaLabelText && <span style={{ opacity: 0.7, marginLeft: 4 }}>{model.deltaLabelText}</span>}
            </div>
          ) : (
            <div data-testid="kpi-delta" style={{
              marginTop: subMarginTop,
              fontSize: subFontSize, color: deltaColor, lineHeight: (cfg.kpiSubMarginTop !== undefined || cfg.kpiSubFontSize !== undefined) ? subLineHeight : 1.4,
              whiteSpace: 'nowrap', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis',
            }}>
              {model.deltaUp === true ? '↑ ' : model.deltaUp === false ? '↓ ' : ''}{model.deltaText}
            </div>
          ))}
          {!model.hasDelta && cfg.noDeltaText && (
            <div data-testid="kpi-delta" style={{
              marginTop: subMarginTop,
              fontSize: subFontSize, lineHeight: subLineHeight, color: valueColor, opacity: 0.7,
              whiteSpace: 'nowrap', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis',
            }}>{cfg.noDeltaText}</div>
          )}
          {model.hasCaption && (
            <div data-testid="kpi-caption" style={{
              marginTop: subMarginTop,
              fontSize: subFontSize, color: subColor, lineHeight: subLineHeight,
              whiteSpace: 'nowrap', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis',
            }}>
              {model.captionText}
            </div>
          )}
        </div>
      </div>
    );
  }

  // 圆环图（donut）：SVG 扇环 + 中心合计/caption + 右侧数值与占比图例（纯 SVG/文本渲染，数据来自标准 xCol/yCol 列绑定）
  if (chartType === 'donut') {
    const htmlPalette = cfg.colorScheme?.length ? cfg.colorScheme : visual?.palette?.length ? visual.palette : readChartPalette(isDark);
    const labelCol = cfg.xCol || cfg.nameCol || view.columns.find((c: string) => typeof renderRows[0]?.[c] === 'string') || view.columns[0];
    const valCol = cfg.yCol || cfg.valCol || view.columns.find((c: string) => typeof renderRows[0]?.[c] === 'number') || view.columns[1];
    let items = renderRows
      .map((r: any) => ({ label: String(r?.[labelCol] ?? ''), value: Number(r?.[valCol]) }))
      .filter((it: { value: number }) => Number.isFinite(it.value) && it.value > 0);
    const maxItems = Number(cfg.maxItems);
    if (maxItems > 0) items = items.slice(0, maxItems);
    const total = items.reduce((s: number, it: { value: number }) => s + it.value, 0);
    const totalDec = cfg.donutTotalDecimals !== undefined ? Number(cfg.donutTotalDecimals) : undefined;
    const totalText = total.toLocaleString('en-US', totalDec !== undefined && Number.isFinite(totalDec)
      ? { minimumFractionDigits: totalDec, maximumFractionDigits: totalDec }
      : { maximumFractionDigits: 0 });
    if (!items.length || total <= 0) {
      return (
        <div className="chart-cell" style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', color: 'hsl(var(--muted-foreground))', fontSize: 13, ...style }}>
          {cfg.emptyText || 'No data'}
        </div>
      );
    }
    const size = Number(cfg.donutSize) > 0 ? Number(cfg.donutSize) : 176;
    const rOuter = size / 2 - 2;
    const innerRatio = Number(cfg.innerRadius) > 0 && Number(cfg.innerRadius) < 1
      ? Number(cfg.innerRadius)
      : (Number(cfg.donutInnerRatio) > 0 && Number(cfg.donutInnerRatio) < 1 ? Number(cfg.donutInnerRatio) : 0.7);
    const rInner = rOuter * innerRatio;
    const padRad = (cfg.donutPadAngle !== undefined ? Number(cfg.donutPadAngle) : 1.5) * Math.PI / 180;
    let cursor = -Math.PI / 2;
    const slices = items.map((it: { label: string; value: number }, i: number) => {
      const sweep = (it.value / total) * Math.PI * 2;
      let a0 = cursor + padRad / 2;
      let a1 = cursor + sweep - padRad / 2;
      if (a1 <= a0) { a0 = cursor; a1 = cursor + sweep; }
      cursor += sweep;
      return { ...it, color: htmlPalette[i % htmlPalette.length], d: donutArcPath(size / 2, size / 2, rOuter, rInner, a0, a1) };
    });
    const legendSwatchRadius = cfg.legendSwatchRadius !== undefined && cfg.legendSwatchRadius !== null && cfg.legendSwatchRadius !== ''
      && Number.isFinite(Number(cfg.legendSwatchRadius)) && Number(cfg.legendSwatchRadius) >= 0
      ? Number(cfg.legendSwatchRadius) : 2;
    const donutBody = (
      <>
        <div style={{ position: 'relative', width: size, height: size, flexShrink: 0 }}>
          <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} role="img" aria-label={chartName || 'donut'}>
            {slices.map((s: any, i: number) => <path key={i} data-testid="donut-slice" d={s.d} fill={s.color} />)}
          </svg>
          <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', pointerEvents: 'none' }}>
            <span data-testid="donut-total" style={{ fontFamily: fontFamilyValue('display'), fontSize: Number(cfg.donutTotalFontSize) || 20, fontWeight: 600, lineHeight: '28px', color: visual?.textColor || 'hsl(var(--foreground))' }}>{totalText}</span>
            {cfg.donutCaption && <span style={{ fontSize: 12, lineHeight: '16px', color: visual?.subTextColor || 'hsl(var(--muted-foreground))' }}>{cfg.donutCaption}</span>}
          </div>
        </div>
        <ul data-testid="donut-legend" style={{ minWidth: 192, flex: 1, margin: 0, padding: 0, listStyle: 'none', fontSize: Number(cfg.donutLegendFontSize) || 14, display: 'flex', flexDirection: 'column', gap: 8 }}>
          {slices.map((s: any, i: number) => (
            <li key={i} style={{ display: 'flex', alignItems: 'center', gap: 8, lineHeight: '20px', color: visual?.textColor || 'hsl(var(--foreground))' }}>
              <span style={{ width: 10, height: 10, borderRadius: legendSwatchRadius, background: s.color, flexShrink: 0 }} />
              <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={s.label}>{s.label}</span>
              <span style={{ fontWeight: 600, fontVariantNumeric: 'tabular-nums' }}>{s.value.toLocaleString('en-US', { maximumFractionDigits: 0 })}</span>
              <span style={{ width: 40, textAlign: 'right', color: visual?.subTextColor || 'hsl(var(--muted-foreground))', fontVariantNumeric: 'tabular-nums' }}>{Math.round(s.value / total * 100)}%</span>
            </li>
          ))}
        </ul>
      </>
    );
    // 通用旋钮 donutVAlign（如 'flex-start'）：圆环与图例组成的整体靠上对齐（内层行内仍互相垂直居中）；未配置保持原整体居中布局
    if (typeof cfg.donutVAlign === 'string' && cfg.donutVAlign.trim()) {
      return (
        <div className="chart-cell" data-testid="donut-chart" style={{
          position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column',
          justifyContent: cfg.donutVAlign.trim(), overflow: 'auto', ...style,
        }}>
          <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'center', gap: 24, flexShrink: 0 }}>
            {donutBody}
          </div>
        </div>
      );
    }
    return (
      <div className="chart-cell" data-testid="donut-chart" style={{
        position: 'absolute', inset: 0, display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'center',
        gap: 24, overflow: 'auto', ...style,
      }}>
        {donutBody}
      </div>
    );
  }

  // 进度排行（progress_rank）：标签 + 右对齐千分位值/占比 + 进度轨道条（保持数据集返回顺序，条宽相对最大值归一）
  if (chartType === 'progress_rank') {
    const htmlPalette = cfg.colorScheme?.length ? cfg.colorScheme : visual?.palette?.length ? visual.palette : readChartPalette(isDark);
    const labelCol = cfg.xCol || cfg.nameCol || view.columns.find((c: string) => typeof renderRows[0]?.[c] === 'string') || view.columns[0];
    const valCol = cfg.yCol || cfg.valCol || view.columns.find((c: string) => typeof renderRows[0]?.[c] === 'number') || view.columns[1];
    let items = renderRows.map((r: any) => ({ label: String(r?.[labelCol] ?? ''), value: Number(r?.[valCol]) || 0, raw: r }));
    const maxItems = Number(cfg.maxItems);
    if (maxItems > 0) items = items.slice(0, maxItems);
    if (!items.length) {
      return (
        <div className="chart-cell" style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', color: 'hsl(var(--muted-foreground))', fontSize: 13, ...style }}>
          {cfg.emptyText || 'No records'}
        </div>
      );
    }
    const maxVal = Math.max(1, ...items.map((it: { value: number }) => it.value));
    const sumVal = items.reduce((s: number, it: { value: number }) => s + Math.max(0, it.value), 0);
    const barHeight = Number(cfg.barHeight) > 0 ? Number(cfg.barHeight) : 6;
    const barGap = cfg.barGap !== undefined ? Number(cfg.barGap) : 12;
    const labelFs = Number(cfg.barLabelFontSize) || 14;
    const valueFs = Number(cfg.barValueFontSize) || 14;
    const pctField = typeof cfg.percentField === 'string' && cfg.percentField ? cfg.percentField : '';
    const suffixText = typeof cfg.percentSuffix === 'string' ? cfg.percentSuffix : '%';
    const pctOf = (it: { value: number; raw: any }): string => {
      if (pctField && it.raw && it.raw[pctField] !== undefined && it.raw[pctField] !== null && it.raw[pctField] !== '') {
        const n = Number(it.raw[pctField]);
        return Number.isFinite(n) ? `${Math.round(n)}${suffixText}` : '';
      }
      return cfg.showPercent === true ? `${Math.round(it.value / Math.max(1, sumVal) * 100)}${suffixText}` : '';
    };
    return (
      <div className="chart-cell" data-testid="progress-rank" style={{
        position: 'absolute', inset: 0, overflowY: 'auto', overflowX: 'hidden',
        display: 'flex', flexDirection: 'column', alignContent: 'flex-start', gap: barGap, ...style,
      }}>
        {items.map((it: { label: string; value: number; raw: any }, i: number) => {
          const pct = pctOf(it);
          return (
            <div key={i} data-testid="progress-rank-row" style={{ flexShrink: 0 }}>
              <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: 12, fontSize: labelFs, lineHeight: '20px', color: visual?.textColor || 'hsl(var(--foreground))' }}>
                <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: 0 }}>{cfg.labelPrefix ? `${cfg.labelPrefix}${it.label}` : it.label}</span>
                <span style={{ flexShrink: 0, fontWeight: 600, fontVariantNumeric: 'tabular-nums', fontSize: valueFs }}>
                  {it.value.toLocaleString('en-US', { maximumFractionDigits: Number(cfg.barValueDecimals ?? 0) })}
                  {pct && <span data-testid="progress-rank-pct" style={{ marginLeft: 6, fontWeight: 400, color: visual?.subTextColor || 'hsl(var(--muted-foreground))' }}>{pct}</span>}
                </span>
              </div>
              <div style={{ marginTop: 6, height: barHeight, borderRadius: 999, background: cfg.barTrackColor || 'hsl(var(--muted))', overflow: 'hidden' }}>
                <div data-testid="progress-rank-bar" style={{
                  height: '100%', width: `${Math.max(0, Math.min(100, it.value / maxVal * 100)).toFixed(1)}%`,
                  borderRadius: 999, background: cfg.barFill || htmlPalette[0],
                }} />
              </div>
            </div>
          );
        })}
      </div>
    );
  }

  // table_value: HTML 表格 + 真分页（服务端按 page_size/page_num 取数，前端不再切片全量）
  if (chartType === 'table_value') {
    const showIndex = cfg?.showIndex !== false;
    const striped = cfg?.striped !== false;
    const paging = data.paging;
    // 页大小以服务端回显为准（它可能把越界请求收到 100），前端只看配置算会错位
    const pageSize = paging?.page_size || pageSizeOf(cfg);
    const serverPaged = !!paging;
    // config.filters 行过滤规则在本分支真实消费（此前只写进 config 无人读，子集表会静默显示全量）
    const rowFilters = tableRowFiltersOf(cfg);
    const allRows = renderRows;
    const filteredRows = filterTableRows(allRows, cfg);

    // Drill-through link config
    const links: Array<{
      column: string;
      target_page_id: number;
      open_mode: 'new_page' | 'modal' | 'same_page';
      param_mapping: Record<string, string>;
    }> = cfg?.links || [];

    const handleCellClick = (col: string, row: any) => {
      const linkDef = links.find(l => l.column === col);
      if (!linkDef || draft) return;

      // Build params from param_mapping: targetParamName -> sourceColumnValue
      const mappedParams: Record<string, any> = {};
      for (const [targetParam, sourceCol] of Object.entries(linkDef.param_mapping || {})) {
        mappedParams[targetParam] = row[sourceCol];
      }

      if (linkDef.open_mode === 'new_page') {
        const qs = new URLSearchParams(mappedParams).toString();
        window.open(`/page/${linkDef.target_page_id}${qs ? '?' + qs : ''}`, '_blank');
      } else if (linkDef.open_mode === 'modal') {
        setModalState({ pageId: linkDef.target_page_id, params: mappedParams });
      } else if (linkDef.open_mode === 'same_page') {
        const setPageParamValue = useDashboardStore.getState().setPageParamValue;
        for (const [targetParam, value] of Object.entries(mappedParams)) {
          setPageParamValue(targetParam, value);
        }
      }
    };

    // 分页口径两分：
    // · 服务端分页（数据集声明了支持分页）—— rows 就是本次那一页，总数来自服务端；
    // · 无分页事实（统计展示型数据集整页返回 / 设计预览 / 对话结果卡）—— 本地切片，
    //   此时“共 N 行”说的是本次查询返回的全部行，不是“拉了多少算多少”。
    const totalRows = serverPaged ? (paging.total ?? filteredRows.length) : filteredRows.length;
    // 服务端真分页时分页条恒显示：拿 enablePagination 关掉它，用户就只看得到首页
    // 且不知道后面还有多少页 —— 与“共 20 行”冒充全量是同一类空承诺
    const enablePagination = serverPaged
      || (cfg?.enablePagination !== false && filteredRows.length > pageSize);
    const totalPages = Math.max(1, Math.ceil(totalRows / pageSize));
    // 当前页以服务端回显为准：改参数后整板重查会回到首页，只跟本地 state 会显错页
    const currentPage = Math.min(Math.max(1, serverPaged ? (paging.page_num || 1) : page), totalPages);
    const rows = serverPaged
      ? filteredRows
      : (enablePagination ? filteredRows.slice((currentPage - 1) * pageSize, currentPage * pageSize) : filteredRows);
    const startIndex = enablePagination ? (currentPage - 1) * pageSize : 0;
    // ES 游标式分页（集群无 PIT）只能从上一页往后走：随机跳页会被服务端拒，按钮就不给
    const canJump = serverPaged ? paging.can_jump !== false : true;

    const goPage = (next: number) => {
      const target = Math.min(Math.max(1, next), totalPages);
      if (target === currentPage) return;
      setPage(target);
      if (serverPaged && chartId) {
        useDashboardStore.getState().refreshSingleChart(chartId, {
          dashboardId, chartName, page_size: pageSize, page_num: target,
        });
      }
    };

    // Generate page numbers to display（仅可跳页时给页码；游标式分页只给顺序按钮）
    const pageNumbers: (number | '...')[] = [];
    if (canJump) {
      if (totalPages <= 7) {
        for (let i = 1; i <= totalPages; i++) pageNumbers.push(i);
      } else {
        pageNumbers.push(1);
        if (currentPage > 3) pageNumbers.push('...');
        for (let i = Math.max(2, currentPage - 1); i <= Math.min(totalPages - 1, currentPage + 1); i++) {
          pageNumbers.push(i);
        }
        if (currentPage < totalPages - 2) pageNumbers.push('...');
        pageNumbers.push(totalPages);
      }
    }

    const btnStyle = (active = false, disabled = false): React.CSSProperties => ({
      display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
      minWidth: 28, height: 26, fontSize: 11, borderRadius: 4,
      border: '1px solid hsl(var(--border))',
      background: active ? 'hsl(var(--primary))' : 'hsl(var(--background))',
      color: active ? 'hsl(var(--primary-foreground))' : disabled ? 'hsl(var(--muted-foreground) / 0.5)' : 'inherit',
      cursor: disabled ? 'default' : 'pointer',
      padding: '0 6px',
      opacity: disabled ? 0.5 : 1,
    });

    const showRefreshBtn = chartId != null && !hideRefresh;
    const tableText = visual?.textColor || (isDark ? '#e2e8f0' : '#111827');
    const tableMuted = visual?.subTextColor || (isDark ? '#94a3b8' : '#475569');
    const tableBorder = visual?.gridColor || (isDark ? '#334155' : '#e2e8f0');
    // 表值图字模旋钮必须在这里真实消费：以前表头色/行高/字号全写死，
    // 挂了 chart_style 字模也没反应（ui-vis-library-style.md §2“存了不生效”即缺陷）。
    const tableHeaderBg = cfg?.headerBg || cfg?.titleBarBg;
    const tableHeaderColor = cfg?.headerColor || tableMuted;
    const tableZebraBg = cfg?.zebraBg || (isDark ? '#ffffff0a' : '#00000005');
    const tableFontSize = Number(cfg?.tableFontSize) || 12;
    const tableRowHeight = Number(cfg?.rowHeight) || 0;
    // 行高旋钮与 KPI valueLineHeight 同口径：数字 >4 视为 px，<=4 为无单位倍数，其余字符串原样；未配时继承默认 1.5
    const cssLineHeight = (raw: unknown): string | number | undefined => {
      if (raw === undefined || raw === null || raw === '') return undefined;
      const n = Number(raw);
      if (Number.isFinite(n)) return n > 4 ? `${n}px` : n;
      return String(raw);
    };
    const tableLineHeight = cssLineHeight(cfg?.tableLineHeight) ?? 1.5;
    const headerLineHeight = cssLineHeight(cfg?.headerLineHeight);
    // 列级对齐口径：数值列整列右对齐，表头与单元格同侧（null/'-' 也跟随列口径）。
    // 以前表头恒左、单元格逐格判型 —— 数值贴右、表头居左视觉错位，null 行还会破坏同列数轴。
    const visibleColumns = visibleTableColumns(view.columns, cfg);
    const numCols = new Set<string>();
    visibleColumns.forEach((col: string) => {
      if (allRows.some((row: any) => row && typeof row[col] === 'number')) numCols.add(col);
    });
    const rightExtra = new Set<string>(Array.isArray(cfg.rightAlignColumns) ? cfg.rightAlignColumns : []);
    const leftExtra = new Set<string>(Array.isArray(cfg.leftAlignColumns) ? cfg.leftAlignColumns : []);
    const percentCols = new Set<string>(Array.isArray(cfg.percentColumns) ? cfg.percentColumns : []);
    const alignOf = (col: string): 'left' | 'right' => leftExtra.has(col) ? 'left' : (numCols.has(col) || rightExtra.has(col) ? 'right' : 'left');
    const colMap: Record<string, string> = cfg.columnLabels || {};
    const decMap: Record<string, number> = cfg.columnDecimals || {};
    const suffixMap: Record<string, string> = cfg.columnSuffix || {};
    const prefixMap: Record<string, string> = cfg.columnPrefix || {};
    const boldCols = new Set<string>(Array.isArray(cfg.boldColumns) ? cfg.boldColumns : []);
    const orderKeys = [...(showIndex ? ['__index__'] : []), ...visibleColumns];
    const firstKey = orderKeys[0];
    const lastKey = orderKeys[orderKeys.length - 1];
    const formatCell = (val: any, col: string): string => {
      if (val === null || val === undefined || val === '') return '-';
      if (typeof val === 'number' && Number.isFinite(val)) {
        const scaled = percentCols.has(col) ? val * 100 : val;
        const autoPctSuffix = percentCols.has(col) && !suffixMap[col] ? '%' : '';
        const dec = decMap[col];
        const txt = dec !== undefined
          ? scaled.toLocaleString('en-US', { minimumFractionDigits: dec, maximumFractionDigits: dec })
          : cfg.numberThousands || percentCols.has(col)
            ? scaled.toLocaleString('en-US', { minimumFractionDigits: percentCols.has(col) ? 1 : 0, maximumFractionDigits: Number.isInteger(scaled) ? (percentCols.has(col) && dec === undefined ? 1 : 0) : 2 })
            : String(scaled);
        return `${prefixMap[col] || ''}${txt}${suffixMap[col] || autoPctSuffix}`;
      }
      return mapDisplayText(val, normalizedLabelMap);
    };
    const badgeSpanStyle = (tone: unknown): React.CSSProperties => cfg.badgePill
      ? { ...badgePillToneStyle(tone), border: '0px solid transparent', borderRadius: 999, padding: '2px 8px', fontSize: 12, fontWeight: 600, lineHeight: '16px' }
      : { ...badgeToneStyle(tone), border: '1px solid', borderRadius: 4, padding: '1px 6px', fontSize: 11, fontWeight: 500, lineHeight: 1.5 };
    const cellBadges = cellBadgeRulesOf(cfg);
    const badgeFlags = badgeFlagRulesOf(cfg);
    const headerStickyBg = tableHeaderBg || (visual?.viewBg && visual.viewBg !== 'transparent' ? visual.viewBg : undefined) || (isDark ? '#0f172a' : '#ffffff');

    if (!rows.length) {
      return (
        <div className="chart-cell" style={{ width: '100%', height: '100%', position: 'relative', display: 'flex', flexDirection: 'column', color: tableText, ...style }}>
          <div style={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 8 }}>
            <div data-testid="table-empty" style={{
              width: '100%', borderWidth: 1, borderStyle: 'dashed', borderColor: 'hsl(var(--border))', borderRadius: 8,
              padding: 24, textAlign: 'center', fontSize: 14, lineHeight: '20px', color: tableMuted,
            }}>{cfg?.emptyText || '暂无数据'}</div>
          </div>
        </div>
      );
    }

    return (
      <div className="chart-cell" style={{ width: '100%', height: '100%', display: 'flex', flexDirection: 'column', position: 'relative', color: tableText, ...style }}>
        {isLoading && (
          <div style={{
            position: 'absolute', inset: 0, zIndex: 10,
            display: 'flex', alignItems: 'center', justifyContent: 'center',
            background: isDark ? 'rgba(0,0,0,0.4)' : 'rgba(255,255,255,0.6)',
            borderRadius: 'inherit', backdropFilter: 'blur(2px)',
          }}>
            <svg width="32" height="32" viewBox="0 0 24 24" fill="none" style={{ animation: 'spin 1s linear infinite' }}>
              <circle cx="12" cy="12" r="10" stroke={isDark ? 'rgba(255,255,255,0.2)' : 'rgba(0,0,0,0.1)'} strokeWidth="3" />
              <path d="M12 2a10 10 0 0 1 10 10" stroke="hsl(var(--primary))" strokeWidth="3" strokeLinecap="round" />
            </svg>
          </div>
        )}
        {showRefreshBtn && (
          <button
            className={`chart-refresh-btn${isLoading ? ' is-active' : ''}`}
            onClick={(e) => {
              e.stopPropagation();
              useDashboardStore.getState().refreshSingleChart(chartId!, { dashboardId, chartName });
            }}
            title={t("k_a6ce897c8e")}
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"
              style={isLoading ? { animation: 'spin 1s linear infinite' } : undefined}>
              <path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />
              <path d="M3 3v5h5" />
              <path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16" />
              <path d="M16 16h5v5" />
            </svg>
          </button>
        )}
        <div style={{ flex: 1, overflow: 'auto', minHeight: 0 }}>
          <table style={{
            width: '100%', borderCollapse: 'collapse',
            fontSize: tableFontSize, lineHeight: tableLineHeight,
          }}>
            <thead>
              <tr style={{ borderBottom: `${Number(cfg.tableBorderWidth) || 2}px solid ${tableBorder}`, position: 'sticky', top: 0, background: tableHeaderBg || (visual?.viewBg && visual.viewBg !== 'transparent' ? visual.viewBg : undefined) || (isDark ? '#0f172a' : '#ffffff'), zIndex: 1, height: tableRowHeight || undefined }}>
                {showIndex && <th style={{
                  padding: cfg.headerCellPadding || '6px 8px', textAlign: 'left',
                  fontWeight: cfg.headerFontWeight !== undefined ? Number(cfg.headerFontWeight) : 500,
                  fontSize: cfg.headerFontSize !== undefined ? Number(cfg.headerFontSize) : undefined,
                  color: tableHeaderColor, width: 40,
                  position: 'sticky', top: 0, background: headerStickyBg, zIndex: 2,
                  ...(headerLineHeight !== undefined ? { lineHeight: headerLineHeight } : {}),
                  ...(cfg.tableFlushEdges ? { paddingLeft: 0 } : {}),
                }}>{cfg.indexLabel || '#'}</th>}
                {visibleColumns.map(col => (
                  <th key={col} style={{
                    padding: cfg.headerCellPadding || '6px 8px', textAlign: alignOf(col),
                    fontWeight: cfg.headerFontWeight !== undefined ? Number(cfg.headerFontWeight) : 500,
                    fontSize: cfg.headerFontSize !== undefined ? Number(cfg.headerFontSize) : undefined,
                    color: tableHeaderColor, whiteSpace: 'nowrap',
                    position: 'sticky', top: 0, background: headerStickyBg, zIndex: 2,
                    ...(headerLineHeight !== undefined ? { lineHeight: headerLineHeight } : {}),
                    ...(cfg.tableFlushEdges && col === firstKey ? { paddingLeft: 0 } : {}),
                    ...(cfg.tableFlushEdges && col === lastKey ? { paddingRight: 0 } : {}),
                  }}>{normalizedLabelMap?.columns?.[col] || (colMap[col] && normalizedLabelMap?.columns?.[colMap[col]]) || colMap[col] || col}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, i) => (
                <tr key={i} style={{
                  borderBottom: cfg.tableLastRowBorder === false && i === rows.length - 1 ? '0px solid transparent' : `1px solid ${tableBorder}`,
                  height: tableRowHeight || undefined,
                  background: striped && i % 2 === 1 ? tableZebraBg : 'transparent',
                }}>
                  {showIndex && <td style={{
                    padding: cfg.cellPadding || '4px 8px', color: tableMuted, fontSize: tableFontSize, textAlign: 'left', fontVariantNumeric: 'tabular-nums',
                    ...(cfg.tableFlushEdges && firstKey === '__index__' ? { paddingLeft: 0 } : {}),
                  }}>{startIndex + i + 1}</td>}
                  {visibleColumns.map(col => {
                    const val = row[col];
                    const isNum = numCols.has(col);
                    const linkDef = links.find(l => l.column === col);
                    const isLink = !!linkDef;
                    const cellBadge = cellBadges.find(b => b.field === col && (b.prefix !== undefined ? String(row[b.field] ?? '').startsWith(b.prefix) : String(row[b.field] ?? '') === b.value));
                    const flags = badgeFlags.filter(b => (b.targetField || b.field) === col && isFlagOn(row[b.field]));
                    return (
                      <td key={col} style={{
                        padding: cfg.cellPadding || '4px 8px',
                        textAlign: alignOf(col),
                        fontFamily: isNum && cfg.tableMonoNumbers !== false ? 'var(--font-mono, monospace)' : undefined,
                        fontVariantNumeric: (isNum || rightExtra.has(col)) ? 'tabular-nums' : undefined,
                        fontWeight: (cfg.boldFirstColumn && col === visibleColumns[0]) || boldCols.has(col) ? 600 : undefined,
                        whiteSpace: 'nowrap',
                        ...(cfg.tableFlushEdges && col === firstKey ? { paddingLeft: 0 } : {}),
                        ...(cfg.tableFlushEdges && col === lastKey ? { paddingRight: 0 } : {}),
                      }}>
                        <span className="inline-flex items-center" style={{ gap: cfg.badgeGap !== undefined ? Number(cfg.badgeGap) : 6 }}>
                          {cellBadge ? (
                          <span data-testid="cell-badge" style={badgeSpanStyle(cellBadge.toneField ? badgeToneOf(row[cellBadge.toneField]) : cellBadge.tone)}>{cellBadge.useCellValue ? formatCell(val, col) : cellBadge.label}</span>
                          ) : isLink ? (
                            <span
                              onClick={(e) => { e.stopPropagation(); handleCellClick(col, row); }}
                              style={{
                                color: 'hsl(210, 100%, 56%)',
                                cursor: 'pointer',
                                textDecoration: 'underline',
                                textUnderlineOffset: 2,
                              }}
                              onMouseOver={(e) => { (e.currentTarget as HTMLElement).style.color = 'hsl(210, 100%, 46%)'; }}
                              onMouseOut={(e) => { (e.currentTarget as HTMLElement).style.color = 'hsl(210, 100%, 56%)'; }}
                            >
                              {val != null ? mapDisplayText(val, normalizedLabelMap) : '-'}
                            </span>
                          ) : (
                            formatCell(val, col)
                          )}
                          {flags.map((f, fi) => (
                          <span key={`${f.field}:${fi}`} data-testid="flag-badge" style={badgeSpanStyle(f.tone)}>{f.label}</span>
                          ))}
                        </span>
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {renderMode !== 'embed' && serverPaged && rowFilters.length > 0 && (
          <div role="alert" style={{
            padding: '3px 8px', borderTop: '1px solid hsl(var(--border))',
            flexShrink: 0, fontSize: 11, color: '#b45309',
            background: 'rgba(245, 158, 11, 0.08)',
          }}>
            本表配置了行过滤规则，但数据集走服务端分页：过滤只作用于当前页返回行，跨页子集请改用带筛选条件的数据集。
          </div>
        )}

        {/* 分页区上方仅保留必要的截断/行过滤提示，ORDER BY 排序提醒按用户要求不再展示 */}
        {/* 行数撞到服务端上限：结果不是全量，必须说出来 —— 不得拿“共 N 行”冒充整张表 */}
        {renderMode !== 'embed' && !serverPaged && data.truncated && (
          <div role="alert" style={{
            padding: '3px 8px', borderTop: '1px solid hsl(var(--border))',
            flexShrink: 0, fontSize: 11, color: '#b45309',
            background: 'rgba(245, 158, 11, 0.08)',
          }}>
            已达单次返回行数上限（{allRows.length} 行），实际结果更多。如需翻页请在数据集开启「支持分页」。
          </div>
        )}

        {/* 分页条：总数与页号一律用服务端回显的事实，不再拿本页行数冒充全量 */}
        {enablePagination && (
          <div style={{
            display: 'flex', alignItems: 'center', justifyContent: 'space-between',
            padding: '4px 8px', borderTop: '1px solid hsl(var(--border))',
            flexShrink: 0, gap: 4, fontSize: 11,
          }}>
            <span style={{ color: 'hsl(var(--muted-foreground))' }}>
              {`共 ${totalRows} 行 · 第 ${currentPage}/${totalPages} 页`}
            </span>
            <div style={{ display: 'flex', alignItems: 'center', gap: 2 }}>
              <button
                style={btnStyle(false, currentPage <= 1)}
                onClick={() => goPage(currentPage - 1)}
                disabled={currentPage <= 1}
                title={t("k_b41561d807")}
              >‹</button>
              {pageNumbers.map((p, idx) =>
                p === '...'
                  ? <span key={`e${idx}`} style={{ padding: '0 4px', color: 'hsl(var(--muted-foreground))' }}>…</span>
                  : <button
                      key={p}
                      style={btnStyle(p === currentPage)}
                      onClick={() => goPage(p as number)}
                    >{p}</button>
              )}
              <button
                style={btnStyle(false, currentPage >= totalPages)}
                onClick={() => goPage(currentPage + 1)}
                disabled={currentPage >= totalPages}
                title={canJump ? '下一页' : '该通道按游标顺序翻页，需逐页往后翻（不可直接跳页）'}
              >›</button>
            </div>
          </div>
        )}

        {/* Drill-through modal */}
        {modalState && (
          <Suspense fallback={null}>
            <ModalPage
              pageId={modalState.pageId}
              params={modalState.params}
              open={!!modalState}
              onClose={() => setModalState(null)}
            />
          </Suspense>
        )}
      </div>
    );
  }

  // Show loading for map charts(加载失败显式报错,不静默卡“加载中”)
  if ((chartType === 'china_map' || chartType === 'world_map') && !mapData) {
    return (
      <div style={{
        display: 'flex', alignItems: 'center', justifyContent: 'center', flexDirection: 'column', gap: 8,
        position: 'absolute', inset: 0, padding: 16, textAlign: 'center',
        color: mapError ? '#b45309' : '#999', fontSize: 12,
      }}>
        {mapError ? `地图底图数据加载失败：${mapError}` : '加载地图数据中...'}
        {mapError && (
          <span style={{ color: '#999' }}>
            该图型依赖外部 topo 底图资源；对话页可改用「地图热力」（复用 UI 字模库地图瓦片）展示地理分布。
          </span>
        )}
      </div>
    );
  }

  const isWidget = chartType.startsWith('widget_');
  const chartOverlays = (
    <>
      {chartId != null && !isWidget && !hideRefresh && (
        <button
          className={`chart-refresh-btn${isLoading ? ' is-active' : ''}`}
          onClick={(e) => {
            e.stopPropagation();
            useDashboardStore.getState().refreshSingleChart(chartId, { dashboardId, chartName });
          }}
          title={t("k_a6ce897c8e")}
        >
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"
            style={isLoading ? { animation: 'spin 1s linear infinite' } : undefined}>
            <path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />
            <path d="M3 3v5h5" />
            <path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16" />
            <path d="M16 16h5v5" />
          </svg>
        </button>
      )}
      {isLoading && (
        <div style={{
          position: 'absolute', inset: 0, zIndex: 10,
          display: 'flex', alignItems: 'center', justifyContent: 'center',
          background: isDark ? 'rgba(0,0,0,0.4)' : 'rgba(255,255,255,0.6)',
          borderRadius: 'inherit',
          backdropFilter: 'blur(2px)',
        }}>
          <svg width="32" height="32" viewBox="0 0 24 24" fill="none" style={{ animation: 'spin 1s linear infinite' }}>
            <circle cx="12" cy="12" r="10" stroke={isDark ? 'rgba(255,255,255,0.2)' : 'rgba(0,0,0,0.1)'} strokeWidth="3" />
            <path d="M12 2a10 10 0 0 1 10 10" stroke="hsl(var(--primary))" strokeWidth="3" strokeLinecap="round" />
          </svg>
        </div>
      )}
      {/* 数值列是字符串形态被解析出来的：显式告知 + 给可行动下一步（no-silent-degradation） */}
      {renderMode !== 'embed' && numeric.coerced.length > 0 && !renderError && (
        <div style={{
          position: 'absolute', left: 8, right: 8, bottom: 4, zIndex: 12,
          fontSize: 10, lineHeight: 1.4, textAlign: 'center', pointerEvents: 'none',
          color: 'hsl(var(--muted-foreground))',
        }}>
          {t('k_259e2859ba')}
        </div>
      )}
      {/* 渲染失败：说清是哪张图、为什么不成，并给可行动下一步（不静默留一片空白） */}
      {!!renderError && (
        <div role="alert" style={{
          position: 'absolute', inset: 0, zIndex: 11,
          display: 'flex', alignItems: 'center', justifyContent: 'center', flexDirection: 'column',
          gap: 6, padding: 16, textAlign: 'center', background: isDark ? 'rgba(0,0,0,0.35)' : 'rgba(255,255,255,0.75)',
          color: '#b45309', fontSize: 12, lineHeight: 1.6,
        }}>
          <span>{chartName ? `「${chartName}」` : '该图表'}渲染失败：{renderError}</span>
          <span style={{ color: '#999' }}>{t("k_f3286ee9f5")}</span>
        </div>
      )}
    </>
  );

  if (comboHtmlLegendOn) {
    const legendPalette = cfg?.colorScheme?.length ? cfg.colorScheme : visual?.palette?.length ? visual.palette : readChartPalette(isDark);
    const legendItems = comboSeriesSpec(cfg, view.columns || [], renderRows || [], legendPalette).series
      .map((s: any) => ({ key: s.key, name: s.name, color: s.color }));
    return (
      <div className="chart-cell" style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden', ...style }}>
        <div data-testid="combo-html-legend" style={{
          display: 'flex', flexWrap: 'wrap', alignItems: 'center', columnGap: 16, rowGap: 4,
          marginBottom: 12, fontSize: 12, lineHeight: '16px', flexShrink: 0,
          color: visual?.subTextColor || 'hsl(var(--muted-foreground))',
        }}>
          {legendItems.map((it: { key: string; name: string; color: string }, i: number) => (
            <span key={`${it.key}:${i}`} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, whiteSpace: 'nowrap' }}>
              <span data-testid="combo-legend-swatch" style={{ width: 10, height: 10, borderRadius: cfg.legendSwatchRadius !== undefined && cfg.legendSwatchRadius !== null && cfg.legendSwatchRadius !== '' && Number.isFinite(Number(cfg.legendSwatchRadius)) && Number(cfg.legendSwatchRadius) >= 0 ? Number(cfg.legendSwatchRadius) : 2, background: it.color, flexShrink: 0 }} />
              {mapLegendText(it.name, normalizedLabelMap)}
            </span>
          ))}
        </div>
        <div ref={containerRef} className="chart-cell" style={{ position: 'relative', flex: 1, minHeight: 0, width: '100%', overflow: 'hidden' }}>
          {chartOverlays}
        </div>
      </div>
    );
  }

  return (
    <div
      ref={containerRef}
      className="chart-cell"
      style={{
        position: 'absolute', inset: 0,
        overflow: 'hidden', ...style,
      }}
    >
      {chartOverlays}
    </div>
  );
}

export default memo(DashboardChartInner);

export interface ChartTypeItem {
  value: string;
  label: string;
  icon: string; // Lucide icon name
  category: 'basic' | 'stat' | 'timeseries' | 'advanced' | 'geo' | 'widget';
}

export const CHART_TYPES: ChartTypeItem[] = [
  // 基础图表
  { value: 'bar', label: '柱状图', icon: 'BarChart3', category: 'basic' },
  { value: 'combo', label: '柱线组合图', icon: 'BarChart3', category: 'basic' },
  { value: 'line', label: '折线图', icon: 'TrendingUp', category: 'basic' },
  { value: 'pie', label: '饼图', icon: 'PieChart', category: 'basic' },
  { value: 'donut', label: '环形图', icon: 'PieChart', category: 'basic' },
  { value: 'area', label: '面积图', icon: 'Activity', category: 'basic' },
  { value: 'scatter', label: '散点图', icon: 'Circle', category: 'basic' },
  { value: 'radar', label: '雷达图', icon: 'Webhook', category: 'basic' },
  { value: 'funnel', label: '漏斗图', icon: 'Filter', category: 'basic' },
  { value: 'waterfall', label: '瀑布图', icon: 'ArrowDownUp', category: 'basic' },
  // 数据展示
  { value: 'text_display', label: '文本展示', icon: 'Type', category: 'stat' },
  { value: 'table_value', label: '表值图', icon: 'Table', category: 'stat' },
  { value: 'big_number_trend', label: '趋势大数字', icon: 'Hash', category: 'stat' },
  { value: 'progress_rank', label: '进度排行', icon: 'BarChart', category: 'stat' },
  { value: 'gauge', label: '仪表盘', icon: 'Gauge', category: 'stat' },
  // 时间序列
  { value: 'timeseries_line', label: '时序折线图', icon: 'LineChart', category: 'timeseries' },
  { value: 'timeseries_bar', label: '时序柱状图', icon: 'BarChart', category: 'timeseries' },
  { value: 'timeseries_area', label: '时序面积图', icon: 'AreaChart', category: 'timeseries' },
  { value: 'calendar_heatmap', label: '日历热力图', icon: 'Calendar', category: 'timeseries' },
  { value: 'bar_race', label: '竞速条形图', icon: 'Trophy', category: 'timeseries' },
  { value: 'timeline_play', label: '时序播放', icon: 'Play', category: 'timeseries' },
  // 高级图表
  { value: 'heatmap', label: '热力图', icon: 'Grid3x3', category: 'advanced' },
  { value: 'boxplot', label: '箱线图', icon: 'Box', category: 'advanced' },
  { value: 'bubble', label: '气泡图', icon: 'Aperture', category: 'advanced' },
  { value: 'sankey', label: '桑基图', icon: 'ArrowRightLeft', category: 'advanced' },
  { value: 'tree', label: '树图', icon: 'GitBranch', category: 'advanced' },
  { value: 'treemap', label: '矩形树图', icon: 'LayoutGrid', category: 'advanced' },
  { value: 'rose', label: '玫瑰图', icon: 'Flower2', category: 'advanced' },
  { value: 'radial_bar', label: '径向柱状图', icon: 'Target', category: 'advanced' },
  { value: 'word_cloud', label: '词云图', icon: 'Cloud', category: 'advanced' },
  // 地理图表
  { value: 'china_map', label: '中国地图', icon: 'Map', category: 'geo' },
  { value: 'world_map', label: '世界地图', icon: 'Globe', category: 'geo' },
  // 参数控件
  { value: 'widget_label', label: '文本展示框', icon: 'Type', category: 'widget' },
  { value: 'widget_text', label: '文本输入框', icon: 'Type', category: 'widget' },
  { value: 'widget_number', label: '数字输入框', icon: 'Hash', category: 'widget' },
  { value: 'widget_date', label: '日期选择器', icon: 'Calendar', category: 'widget' },
  { value: 'widget_daterange', label: '日期范围', icon: 'Calendar', category: 'widget' },
  { value: 'widget_select', label: '下拉选择框', icon: 'List', category: 'widget' },
  { value: 'widget_multi_select', label: '多选下拉框', icon: 'ListChecks', category: 'widget' },
  { value: 'widget_search', label: '搜索按钮', icon: 'Search', category: 'widget' },
  { value: 'widget_reset', label: '重置按钮', icon: 'RotateCcw', category: 'widget' },
  { value: 'widget_export', label: '导出按钮', icon: 'Download', category: 'widget' },
  // 展示型控件：不写参数，只把服务端算好的结论放在看板上
  { value: 'widget_decision', label: '决策建议卡', icon: 'ListChecks', category: 'widget' },
];

export const CHART_TYPE_CATEGORIES = [
  { key: 'basic', label: '基础图表' },
  { key: 'stat', label: '数据展示' },
  { key: 'timeseries', label: '时间序列' },
  { key: 'advanced', label: '高级图表' },
  { key: 'geo', label: '地理图表' },
  { key: 'widget', label: '参数控件' },
] as const;

/**
 * 图表类型业务名（渲染期经 i18n 解析，切语言即时生效）。
 * CHART_TYPES.label 保留给尚未迁移的消费方；新消费方一律用本函数。
 */
export function chartTypeLabel(value: string): string {
  const key = `dashboard:chartTypes.${value}`;
  if (i18n.exists(key)) return i18n.t(key as 'dashboard:chartTypes.bar');
  return CHART_TYPES.find(c => c.value === value)?.label || value;
}

/** 图表分类业务名（同 chartTypeLabel 口径；CHART_TYPE_CATEGORIES.label 保留给未迁移消费方）。 */
export function chartCategoryLabel(key: string): string {
  const k = `dashboard:chartCategories.${key}`;
  if (i18n.exists(k)) return i18n.t(k as 'dashboard:chartCategories.basic');
  return CHART_TYPE_CATEGORIES.find(c => c.key === key)?.label || key;
}
