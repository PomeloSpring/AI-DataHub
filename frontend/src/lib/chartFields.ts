/**
 * 图表字段映射推断（纯函数，可单测）— Chat 图表卡 / 报告图位共用。
 *
 * 为什么要有这一层：图表数据的 `columns/rows` 只描述形状，**谁当 X、谁当系列**必须选对。
 * 历史缺陷（用户可见）：数据为「时间 × 对象 × 数量」时，旧逻辑一律把"基数最大的字符串列"
 * 当 X，于是 `X=对象、分组=时间`，`timeseries_line` 把 3 个时间点画成 3 条系列、
 * 横轴变成 5 个对象 —— 标题写着"时间横轴，对象为分组"，图却是反的。
 *
 * 口径：
 * - 时序/趋势图型（timeseries_*、line、area、竞速/播放/日历）**有可识别时间列时，时间列必须是 X**；
 * - 其余图型保持原行为（基数最大的字符串列当分类轴，多系列信息量最大）；
 * - 服务端 `field_hints.time_col`（render_chart 已判定的列角色）优先于本地值形态识别：
 *   列名"日期/月份"但取值不是标准日期串时，本地认不出、服务端认得，不能再猜错一次；
 * - 分组列 = 除 X 外的字符串列（基数 2~20），X 是时间轴时不再把别的时间列当分组（那是第二条时间轴）。
 */

/** 服务端随图表数据下发的字段角色提示（缺省不影响推断）。 */
export interface ChartFieldHints {
  /** 时间列（服务端按列名/取值判定的结果） */
  timeCol?: string;
}

export interface ChartFieldMapping {
  /** 分类/时间轴 */
  xCol: string;
  /** 数值轴 */
  yCol: string;
  /** 系列（分组）；空串 = 单系列 */
  groupCol: string;
}

/** 需要把时间列放在 X 轴上的图型（依赖时间演进语义，而不是"基数最大的类别"）。 */
const TIME_AXIS_CHART_TYPES = new Set([
  'timeseries_line', 'timeseries_bar', 'timeseries_area',
  'line', 'area',
  'bar_race', 'timeline_play', 'calendar_heatmap', 'combo',
]);

export function isTimeAxisChartType(chartType?: string): boolean {
  return !!chartType && TIME_AXIS_CHART_TYPES.has(chartType);
}

// Helper: detect if a column contains time/date values
export function isTimeColumn(values: any[]): boolean {
  if (!values.length) return false;
  const sample = values.slice(0, 10);
  const timePatterns = [
    /^\d{4}-\d{2}-\d{2}/,
    /^\d{4}\/\d{2}\/\d{2}/,
    /^\d{4}\d{2}\d{2}/,
    /^\d{2}:\d{2}:\d{2}/,
    /^\d{10,13}$/,
  ];
  return sample.every(v => {
    const str = String(v);
    return timePatterns.some(p => p.test(str)) || !isNaN(Date.parse(str));
  });
}

function uniqueCount(rows: Record<string, any>[], col: string): number {
  return new Set(rows.map(r => r[col])).size;
}

/**
 * 推断字段映射。`columns/rows` 的取值类型判定与 ChartPicker 原逻辑一致（看首行类型），
 * 保证"服务端说合格的数据"在前端不会因判定口径不同而选错列。
 */
export function inferChartFields(
  columns: string[],
  rows: Record<string, any>[],
  chartType?: string,
  hints?: ChartFieldHints,
): ChartFieldMapping {
  const cols = columns || [];
  const data = rows || [];
  const head = (data[0] || {}) as Record<string, any>;
  const stringCols = cols.filter(c => typeof head[c] === 'string');
  const numericCols = cols.filter(c => typeof head[c] === 'number');

  const hintedTime = hints?.timeCol && cols.includes(hints.timeCol) ? hints.timeCol : '';
  const timeCols = stringCols.filter(c => isTimeColumn(data.map(r => r[c])));
  const timeAxis = hintedTime || timeCols[0] || '';

  let xCol = '';
  if (isTimeAxisChartType(chartType) && timeAxis) {
    xCol = timeAxis;
  } else {
    // 原口径：基数最大的字符串列（类别轴承载信息量最大）
    xCol = [...stringCols].sort((a, b) => uniqueCount(data, b) - uniqueCount(data, a))[0]
      || cols[0] || '';
  }

  const yCol = numericCols[0] || cols[1] || '';

  const groupCol = stringCols
    .filter(c => c !== xCol && !(xCol === timeAxis && timeCols.includes(c)))
    .map(c => ({ c, n: uniqueCount(data, c) }))
    .filter(o => o.n >= 2 && o.n <= 20)
    .sort((a, b) => a.n - b.n)[0]?.c || '';

  return { xCol, yCol, groupCol };
}
