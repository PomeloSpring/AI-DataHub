import { isVisUsable, type VisCategory, type VisComponent } from '@/api/visLibrary';
import { sanitizeMotion } from './motion';
import type { DashboardChart } from '@/stores/dashboardStore';

export interface LocalVisual {
  mode?: 'light' | 'dark'; palette?: string[]; viewBg?: string; popoverBg?: string;
  textColor?: string; subTextColor?: string; gridColor?: string;
}
export interface VisSnapshot {
  version: 1; category: VisCategory; code: string; revision?: string;
  style_config: Record<string, any>;
}
export type Rect = { x: number; y: number; w: number; h: number };
// barFade/barCap/axisLabelSize = AS 风格柱图与字模旋钮(素材 design-service 预设的「上深下浅同色系渐隐 +
// 4px 柱顶帽」与 chartTypography.axisLabelSize/legendSize=12px),
// 由 DashboardChart 的 bar/timeseries_bar/waterfall/默认柱图分支经 barBodyStyle/withBarCap/axisLabelStyle 真实消费。
// areaFade = 面积图竖向渐隐开关（未配=默认开、数值=顶部 alpha、false=平涂），
// 不登记进白名单会被入库即剥（"存了不生效"那类缺陷）
const VISUAL_KEYS = ['colorScheme', 'gradient', 'barFade', 'barCap', 'axisLabelSize', 'borderRadius', 'showLabel', 'smooth', 'lineWidth',
  'areaFill', 'areaFade', 'areaOpacity', 'innerRadius', 'legend', 'thresholds', 'gridColor', 'valueColor', 'labelColor',
  'cardBg', 'cardBorder', 'glow', 'cornerAccent', 'showCornerBrackets', 'borderStyle',
  'titleBarBg', 'titleColor', 'showUnderline', 'underlineColor', 'titleFontSize', 'titleFontWeight', 'cardRadius',
  // 分析画布字模旋钮(DataProfileCard/GraphCard/AnimatedTimeChart/DataGrid 消费,纯展示参数)
  'topN', 'bins', 'speedMs', 'rowHeight', 'headerBg', 'zebraBg',
  // 表值图（HTML 表格）字模旋钮：以前表头色/行高/表格字号在渲染里写死，挂字模不生效（§2“存了不生效”）
  'headerColor', 'tableFontSize',
  // 主题包承载的整套视觉语言旋钮（KPI 排版 / 坐标轴 / 卡片标题与内距 / 进度排行 / 圆环 / 表格与药丸徽标 / 柱线组合）
  'valueFontSize', 'valueFontWeight', 'valueFontFamily', 'valueLineHeight',
  'kpiShowLabel', 'kpiLabel', 'kpiLabelColor', 'kpiLabelFontSize', 'kpiSubFontSize', 'kpiCaptionColor', 'kpiDeltaColor', 'kpiSubMarginTop',
  'kpiGap', 'kpiValueOffset', 'kpiJustify', 'kpiAlign', 'kpiBareCard',
  'showGrid', 'xGrid', 'axisLine', 'axisTick', 'axisLabelWeight', 'barMaxWidth',
  'cardPadding', 'headerPadding', 'headerMarginBottom', 'showDescription', 'titleFontFamily',
  'barHeight', 'barGap', 'barTrackColor', 'barFill', 'barValueFontSize', 'barLabelFontSize',
  'percentSuffix', 'percentField', 'showPercent', 'maxItems', 'labelPrefix', 'emptyText', 'noDeltaText', 'barValueDecimals', 'kpiDeltaStyle', 'percentColumns',
  'donutSize', 'donutInnerRatio', 'donutPadAngle', 'donutCaption', 'donutLegendFontSize', 'donutTotalFontSize',
  'tableBorderWidth', 'headerCellPadding', 'cellPadding', 'headerFontSize', 'headerFontWeight', 'tableLineHeight', 'headerLineHeight',
  'numberThousands', 'tableMonoNumbers', 'boldFirstColumn', 'boldColumns', 'badgePill',
  'tableFlushEdges', 'tableLastRowBorder', 'showIndex', 'striped', 'enablePagination', 'pageSize', 'indexLabel',
  'hiddenColumns', 'rightAlignColumns', 'seriesField', 'defaultKind',
  'areaStrokeWidth', 'htmlLegend', 'leftAlignColumns', 'donutTotalDecimals', 'emptyDashed', 'badgeGap',
  // 图例色块圆角与圆环纵向对齐：通用旋钮，未配置时保持默认外观（色块 2px、圆环组居中）
  'legendSwatchRadius', 'donutVAlign', 'kpiDeltaLineHeight',
  'nodeBg', 'nodeBorder', 'edgeColor', 'direction', 'nodeWidth', 'nodeHeight', 'ranksep', 'nodesep'];
const TOP_KEYS = ['backgroundColor', 'backgroundImage', 'backgroundSize', 'overlay',
  'mode', 'palette', 'viewBg', 'popoverBg', 'textColor', 'subTextColor', 'gridColor'];
const WIDGET_KEYS = ['backgroundColor', 'textColor', 'borderColor', 'borderWidth', 'borderStyle',
  'borderRadius', 'padding', 'fontSize', 'fontWeight', 'opacity', 'boxShadow', 'verticalAlign', 'horizontalAlign',
  // 紧凑排版旋钮: 控件内层 input 与 label 真实消费(见 DashboardChart 控件分支), 漏登记会被入库即剥
  'lineHeight', 'height', 'gap', 'labelWidth'];
/**
 * 图形样式（画布类产物）旋钮 = **第三套命名空间**，与 chart_style / widget_style 并列且不得混挂
 * （`.qoder/rules/ui-vis-library-style.md` §1）。
 *
 * 为什么字号/间距/圆角也要进令牌而不只是配色：用户反馈「Qoder 画布比我们好看」，差距一半在配色、
 * 一半在**同一套排版语汇**（节点尺寸一致、字号四档、编号圆徽统一、图例分栏）。这些若留给模型每次
 * 手搓，同一轮对话里的三张图就会各画各的 —— 令牌化之后模型只写拓扑与语义档位。
 *
 * 漏登记这里的后果与 VISUAL_KEYS/WIDGET_KEYS 同族：入库即剥，表现为「改了图形字模画布没反应」。
 */
const DIAGRAM_KEYS = [
  // 节点几何与描边
  'nodeFill', 'nodeStroke', 'nodeTextColor', 'nodeRadius', 'nodeStrokeWidth', 'nodePadding',
  'nodeMinWidth', 'nodeMinHeight', 'nodeShadow',
  // 字号阶梯（统一观感的主力旋钮）
  'titleFontSize', 'titleFontWeight', 'nodeFontSize', 'labelFontSize', 'legendFontSize', 'fontFamily',
  // 连线与连线标签
  'edgeColor', 'edgeWidth', 'edgeDash', 'edgeCurvature', 'arrowSize',
  'edgeLabelBg', 'edgeLabelColor', 'edgeLabelFontSize',
  // 转移编号圆徽（状态机/流程图的「① 开始处理」）
  'badgeBg', 'badgeColor', 'badgeSize',
  // 泳道与分组容器
  'laneBg', 'laneStroke', 'laneRadius', 'laneTitleColor', 'laneTitleFontSize', 'lanePadding',
  'groupBg', 'groupStroke', 'groupTextColor', 'groupTitleFontSize',
  // 画布底、网格与图例排布
  'background', 'gridColor', 'legendColumns', 'ranksep', 'nodesep',
];
/** 状态语义档位：模型只标 `kind`，颜色/形状由字模决定（禁止 spec 里角色值）。 */
const DIAGRAM_STATE_KINDS = ['start', 'normal', 'decision', 'pending', 'terminal', 'error'] as const;
const DIAGRAM_STATE_KEYS = ['fill', 'stroke', 'text', 'dash', 'shape'];
export type DiagramKind = 'flowchart' | 'state_machine' | 'architecture' | 'sequence' | 'mindmap';
export type DiagramStateKind = typeof DIAGRAM_STATE_KINDS[number];
const safeString = (v: string) => !/url\s*\(|javascript:|expression\s*\(|<|>|[;{}]/i.test(v);
function safeValue(v: unknown): any {
  if (typeof v === 'string') return safeString(v) && v.length < 2048 ? v : undefined;
  if (typeof v === 'number') return Number.isFinite(v) ? v : undefined;
  if (typeof v === 'boolean') return v;
  if (Array.isArray(v)) return v.slice(0, 64).map(safeValue).filter(x => x !== undefined);
  return undefined;
}
function pick(source: any, keys: string[]): Record<string, any> {
  const result: Record<string, any> = {};
  for (const key of keys) {
    const value = safeValue(source?.[key]);
    if (value !== undefined) result[key] = value;
  }
  return result;
}
const cleanMapKey = (v: unknown): string =>
  typeof v === 'string' && v.trim().length > 0 && v.length <= 128 && !/[<>;{}]/.test(v) ? v.trim() : '';
/** 表格列名 → 标签/后缀/小数位等对象旋钮的净化（键与值都限安全短文本） */
function cleanStringMap(raw: unknown): Record<string, string> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(raw)) {
    const key = cleanMapKey(k);
    const val = typeof v === 'number' && Number.isFinite(v) ? String(v)
      : typeof v === 'string' && safeString(v) && v.length <= 80 ? v : undefined;
    if (key && val !== undefined) out[key] = val;
  }
  return Object.keys(out).length ? out : undefined;
}
function cleanNumberMap(raw: unknown): Record<string, number> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const out: Record<string, number> = {};
  for (const [k, v] of Object.entries(raw)) {
    const key = cleanMapKey(k);
    const n = Number(v);
    if (key && Number.isFinite(n) && n >= 0 && n <= 6) out[key] = Math.floor(n);
  }
  return Object.keys(out).length ? out : undefined;
}
/** 柱线组合系列声明：只收白名单字段，颜色/类型名安全校验，防对象数组被 safeValue 整段剥掉 */
function cleanSeriesDefs(raw: unknown): Record<string, any>[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const out: Record<string, any>[] = [];
  for (const item of raw.slice(0, 16)) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
    const key = cleanMapKey(item.key);
    if (!key) continue;
    const row: Record<string, any> = { key };
    const name = typeof item.name === 'string' && safeString(item.name) ? item.name.trim().slice(0, 80) : '';
    const field = cleanMapKey(item.field);
    const kind = ['bar', 'line', 'area'].includes(item.kind) ? item.kind : undefined;
    const color = typeof item.color === 'string' && safeString(item.color) && item.color.length <= 120 ? item.color : undefined;
    if (name) row.name = name;
    if (field) row.field = field;
    if (kind) row.kind = kind;
    if (color) row.color = color;
    if (typeof item.right === 'boolean') row.right = item.right;
    out.push(row);
  }
  return out.length ? out : undefined;
}
export function visualConfig(config: any) {
  const result = pick(config, VISUAL_KEYS);
  if (config?.axisStyle) result.axisStyle = pick(config.axisStyle, ['gridColor']);
  const columnLabels = cleanStringMap(config?.columnLabels);
  const columnSuffix = cleanStringMap(config?.columnSuffix);
  const columnPrefix = cleanStringMap(config?.columnPrefix);
  const columnDecimals = cleanNumberMap(config?.columnDecimals);
  const series = cleanSeriesDefs(config?.series);
  if (columnLabels) result.columnLabels = columnLabels;
  if (columnSuffix) result.columnSuffix = columnSuffix;
  if (columnPrefix) result.columnPrefix = columnPrefix;
  if (columnDecimals) result.columnDecimals = columnDecimals;
  if (series) result.series = series;
  return result;
}
/** CSS 渐变背景：外层卡片 CSS background 直接支持，但不能塞进 G2 canvas viewFill/stroke。 */
export function isCssGradientBg(value: unknown): value is string {
  return typeof value === 'string' && /^\s*(repeating-)?(linear|radial|conic)-gradient\s*\(/i.test(value);
}
/**
 * 图表画布（G2 viewFill / 扇区描边）的安全背景色：
 * - cardBg 为实色 → 原样使用（与外层卡片同色）；
 * - cardBg 为 CSS 渐变 → 返回 'transparent'，让外层卡片 CSS background 透出完整渐变，
 *   避免把 'linear-gradient(...)' 交给 canvas fillStyle（非法值会被忽略成黑底或默认色）。
 */
export function chartCanvasBackground(cardBg: unknown, fallback?: string): string {
  if (typeof cardBg !== 'string' || !cardBg.trim()) return fallback || '';
  return isCssGradientBg(cardBg) ? 'transparent' : cardBg;
}
/**
 * 图形样式净化：标量走 DIAGRAM_KEYS 白名单，`stateKinds` 是唯一的嵌套结构（按档位深合并）。
 *
 * 为什么单独一个净化器而不是往 pick 里加嵌套支持：`sanitizeStyle` 对未知键是**剥**，
 * 直接把 stateKinds 交给 pick 会被整段丢掉（与动效字模四段结构同一类“存了不生效”缺陷）。
 */
export function sanitizeDiagram(style: any): Record<string, any> {
  const out = pick(style, DIAGRAM_KEYS);
  const source = style?.stateKinds;
  const kinds: Record<string, any> = {};
  if (source && typeof source === 'object' && !Array.isArray(source)) {
    for (const k of DIAGRAM_STATE_KINDS) {
      const v = source[k];
      if (v && typeof v === 'object' && !Array.isArray(v)) {
        const sub = pick(v, DIAGRAM_STATE_KEYS);
        if (Object.keys(sub).length) kinds[k] = sub;
      }
    }
  }
  if (Object.keys(kinds).length) out.stateKinds = kinds;
  return out;
}
/** 档位子段必须**逐键**合并：整段覆盖会让主题包只改 start 时把字模的 terminal 一起抹掉。 */
function mergeDiagramTokens(...layers: Record<string, any>[]): Record<string, any> {
  const out: Record<string, any> = {};
  const kinds: Record<string, any> = {};
  for (const layer of layers) {
    if (!layer) continue;
    for (const [k, v] of Object.entries(layer)) {
      if (k === 'stateKinds') continue;
      if (v !== undefined) out[k] = v;
    }
    for (const [k, sub] of Object.entries(layer.stateKinds || {})) {
      kinds[k] = { ...(kinds[k] || {}), ...(sub as Record<string, any>) };
    }
  }
  if (Object.keys(kinds).length) out.stateKinds = kinds;
  return out;
}
export function sanitizeStyle(style: any): Record<string, any> {
  const result = pick(style, TOP_KEYS);
  if (style?.config) result.config = visualConfig(style.config);
  // 控件样式字模的旋钮走 WIDGET_KEYS 白名单（backgroundColor/height/gap/labelWidth…）；
  // 不登记就会被入库即剥，表现为“选了控件字模没反应”。
  if (style?.widgetStyle) result.widgetStyle = pick(style.widgetStyle, WIDGET_KEYS);
  // 图形样式字模（diagram_style）走第三套命名空间，含 stateKinds 深结构，需自己的净化器
  if (style?.diagramStyle) result.diagramStyle = sanitizeDiagram(style.diagramStyle);
  if (style?.grid) {
    const g = style.grid;
    result.grid = pick(g, ['canvasW', 'canvasH', 'cols']);
    if (typeof g.rows === 'number') result.grid.rows = g.rows;
    if (Array.isArray(g.rows)) result.grid.rows = g.rows.slice(0, 50).map((r: any) => pick(r, ['cols', 'ratio']));
    if (g.kpiRow) result.grid.kpiRow = pick(g.kpiRow, ['height', 'count']);
    if (Array.isArray(g.columns)) result.grid.columns = g.columns.slice(0, 20).map((c: any) => pick(c, ['width', 'role']));
    if (Array.isArray(g.positions)) result.grid.positions = g.positions.slice(0, 500).map((p: any) => pick(p, ['x', 'y', 'w', 'h']));
  }
  return result;
}
export const snapshotComponent = (c: VisComponent): VisSnapshot => ({
  version: 1, category: c.category, code: c.code, revision: c.updated_at,
  // 动效字模的 style_config 是四段结构（enter/chart/transition/reveal），要走自己的净化器：
  // 交给 sanitizeStyle 会把四段当未知键剥干净，下架后的快照兜底直接失效（“存了不生效”同类）
  style_config: c.category === 'theme_pack' ? sanitizePack(c.style_config)
    : c.category === 'motion_preset' ? sanitizeMotion(c.style_config).spec
    : sanitizeStyle(c.style_config),
});
export const COMPONENT_SLOT: Partial<Record<VisCategory, string>> = {
  screen_background: 'background', color_theme: 'colorTheme', kpi_card: 'cardStyle',
  decoration_frame: 'decoration', layout_template: 'layout', chart_style: 'chartStyle',
  // 控件样式字模：写 style_config.widgetStyle 段，汇入 cfg.widgetStyle（与图表 config 分命名空间）
  widget_style: 'widgetStyle',
  // 图形样式字模：写 style_config.diagramStyle 段，由 resolveDiagramStyle 单点消费
  diagram_style: 'diagramStyle',
  theme_pack: 'themePack',
  // 动效预设：板级挂载（入场/切板/图表入场由 lib/motion 统一解析），不属单图旋钮
  motion_preset: 'motion',
};
// 主题包结构: { mode, palette, background, card, decoration, charts{default,<type>}, widgets{default,<type>} }
// 卡片作用域样式: 把 borderRadius 归一为 cardRadius, 避免与图表标记的圆角(borderRadius)冲突。
function toCardStyle(v: any): Record<string, any> {
  const out = visualConfig(v);
  if (out.cardRadius === undefined && out.borderRadius !== undefined) out.cardRadius = out.borderRadius;
  delete out.borderRadius;
  return out;
}
export interface ThemePackShell {
  /** CSS 自定义属性名后缀（不带 `--`），值写 hex 或 HSL 三元组；消费方统一转 HSL 三元组写 `<html>` */
  colors?: Record<string, string>;
  /** 原样写入的 CSS 变量（键必须以 `--` 开头，如 `--font-sans` / `--font-display` / `--radius`） */
  vars?: Record<string, string>;
  /** 字体样式表地址（仅 https，单独白名单：Google Fonts URL 的 `wght@400;500` 含分号，不能套禁分号的 safeString） */
  fontUrl?: string;
}
const HSL_TRIPLE_RE = /^\d{1,3}(?:\.\d+)?\s+\d{1,3}(?:\.\d+)?%\s+\d{1,3}(?:\.\d+)?%(?:\s*\/\s*(?:0(?:\.\d+)?|1(?:\.0+)?|\d{1,3}(?:\.\d+)?%))?$/;
const HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/;
export function sanitizeShell(raw: any): ThemePackShell {
  const out: ThemePackShell = {};
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
  if (raw.colors && typeof raw.colors === 'object' && !Array.isArray(raw.colors)) {
    const colors: Record<string, string> = {};
    for (const [k, v] of Object.entries(raw.colors)) {
      if (!/^[a-zA-Z][a-zA-Z0-9-]*$/.test(k) || typeof v !== 'string') continue;
      const val = v.trim();
      if (HEX_COLOR_RE.test(val) || HSL_TRIPLE_RE.test(val)) colors[k] = val;
    }
    if (Object.keys(colors).length) out.colors = colors;
  }
  if (raw.vars && typeof raw.vars === 'object' && !Array.isArray(raw.vars)) {
    const vars: Record<string, string> = {};
    for (const [k, v] of Object.entries(raw.vars)) {
      if (!/^--[a-zA-Z0-9-]+$/.test(k) || typeof v !== 'string') continue;
      const val = v.trim();
      if (val && val.length <= 160 && safeString(val)) vars[k] = val;
    }
    if (Object.keys(vars).length) out.vars = vars;
  }
  if (typeof raw.fontUrl === 'string') {
    const u = raw.fontUrl.trim();
    if (u.length <= 512 && /^https:\/\/[a-zA-Z0-9.\-/_?=&:%+@~;]+$/.test(u)) out.fontUrl = u;
  }
  return out;
}
export function sanitizePack(style: any): Record<string, any> {
  const s = style || {};
  const map = (src: any, fn: (v: any) => any) => {
    const out: Record<string, any> = {};
    for (const [k, v] of Object.entries(src || {})) if (v && typeof v === 'object' && !Array.isArray(v)) out[k] = fn(v);
    return out;
  };
  const shell = sanitizeShell(s.shell);
  return {
    ...pick(s, ['viewBg', 'popoverBg', 'textColor', 'subTextColor', 'gridColor']),
    mode: s.mode === 'dark' || s.mode === 'light' ? s.mode : undefined,
    palette: Array.isArray(s.palette) ? s.palette.filter((v: unknown) => typeof v === 'string' && safeString(v)).slice(0, 64) : undefined,
    background: pick(s.background, ['backgroundColor', 'backgroundImage', 'backgroundSize', 'overlay']),
    card: toCardStyle(s.card || {}),
    decoration: toCardStyle(s.decoration || {}),
    charts: map(s.charts, visualConfig),
    widgets: map(s.widgets, (v) => pick(v, WIDGET_KEYS)),
    // 画布类产物（流程图/状态机/架构图/时序图/脑图）的排版语汇：与 charts/widgets 同层、不同命名空间
    diagrams: map(s.diagrams, sanitizeDiagram),
    // 系统外壳（侧栏/背景/主色/字体/圆角）段：仅非空时挂载，保持无 shell 主题包的既有形状不变
    ...(Object.keys(shell).length ? { shell } : {}),
  };
}
/**
 * 表面 id → 主题包查找时的**等效主题**。
 *
 * `studio` 是模式专属外壳（globals.css `.studio`），没有对应的 `tp_studio` 字模包；
 * 图表色板/线型沿用 `tp_dark`（同为暗底），外壳的边框/圆角/密度由 CSS 令牌负责。
 * 不映射的话 `themePackFor('studio')` 会回退到 `tp_datafoundry`（浅底包），
 * 出现「页面是厚重深灰、图表卡片却是浅色」的割裂。
 *
 * 注：要真给 Studio 一套专属图表包，得在 UI 字模库新增 `tp_studio`（走管理页写入口），
 * 然后把这里改回精确匹配 —— 那是字模库资产，不是代码里拼一份。
 */
const PACK_THEME_ALIAS: Record<string, string> = { studio: 'dark' };

/** 主题 id 的**精确**主题包（不含 datafoundry 兜底）。 */
export const themePackExact = (theme: string | undefined, items: VisComponent[]): VisComponent | undefined =>
  !!theme && items.find(c => c.category === 'theme_pack' && c.code === `tp_${PACK_THEME_ALIAS[theme] || theme}`) || undefined;

export function themePackFor(theme: string | undefined, items: VisComponent[]): VisComponent | undefined {
  // 未指定主题（如嵌入 SDK 无全局主题）不套任何包，走组件默认渲染
  if (!theme) return undefined;
  // 消费方传入的 items 已是"在用"口径（useVisLibrary 默认剔除下架/禁用），这里不再二次判定
  return themePackExact(theme, items)
    || items.find(c => c.category === 'theme_pack' && c.code === 'tp_datafoundry');
}

/**
 * 主题 id ↔ UI 字模库主题包（`tp_<theme>`）的可用性裁决 —— 系统主题菜单的唯一判断口径。
 *
 * - `blocked`：包在库里但已禁用或已下架 → 该主题**不可选**。禁用是"停用但保留"，
 *   不得静默换成别套主题包（那会出现"外壳还是亮色、图表已是另一套配色"的半截状态）；
 * - `absent`：库里根本没有这个包（未 seed 的存量库、只存在于 CSS 的主题）→ 维持可选，
 *   主题外壳由 globals.css 调色板决定，与字模库无关；
 * - `usable`：包在用。
 *
 * 判定必须拿**全量**清单（`useVisLibrary(true, true)`），否则区分不出"被禁用"与"不存在"。
 */
export function themePackAvailability(theme: string, items: VisComponent[]):
  { state: 'usable' | 'blocked' | 'absent'; pack?: VisComponent; reason?: string } {
  const pack = items.find(c => c.category === 'theme_pack' && c.code === `tp_${theme}`);
  if (!pack) return { state: 'absent' };
  if (isVisUsable(pack)) return { state: 'usable', pack };
  const state = !pack.is_active ? '已下架' : '已在 UI 字模库禁用';
  return { state: 'blocked', pack, reason: `主题包「${pack.name}」${state}` };
}
export function resolveComponent(ref: unknown, snapshot: VisSnapshot | undefined, items: VisComponent[]) {
  // 字模库是事实源（“活字”）：命中在用字模就按最新定义渲染 —— 改字模应当即时反映到所有已挂载的看板，
  // 不需要重挂/重存（ui-vis-library-style.md §3）。快照**只**在字模下架/缺失时兜底，保证历史大屏不花屏。
  const component = items.find(c => String(c.id) === String(ref) || (!!ref && c.code === ref))
    || (snapshot?.code ? items.find(c => c.code === snapshot.code) : undefined);
  if (component) return sanitizeStyle(component.style_config);
  if (snapshot?.version === 1 && snapshot.style_config) return sanitizeStyle(snapshot.style_config);
  return undefined;
}
const finite = (v: unknown, fallback: number) => typeof v === 'number' && Number.isFinite(v) ? v : fallback;
// 非法尺寸（≤0 / NaN）回落到默认尺寸；合法的小尺寸原样保留。
const positive = (v: unknown, fallback: number) => typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : fallback;
const DEFAULT_CHART_SIZE = { w: 400, h: 300 };

/**
 * 尺寸下限：**只留防塌陷的 1×1**，其余交给人主动控制。
 *
 * 曾经按类型分级设下限（按钮 48×24、日期范围 220×32、图表 200×150…），但用户把它拖到“最小”
 * 之后最终渲染仍然偏大 —— 一个搜索按钮占 227×64。现在下限退到网格量子级，想多小就多小；
 * 唯一保留的是不能压成 0/负（否则卡片彻底不渲染，且读取时会跳回自然尺寸造成前后不一致）。
 */
export function minSizeOf(_chartType?: string): { w: number; h: number } {
  return { w: 1, h: 1 };
}

/**
 * 参数控件默认尺寸：基准口径 = 「设备数据流」看板的现网尺寸（人工调优过、观感对齐）。
 *
 * 两条口径同时成立：
 * ① **高度统一**（`WIDGET_DEFAULT_HEIGHT`，10 行 = 40px）—— 同一排控件上下对齐；
 *    旧默认按类型给 24/28/32/64px，落到页面网格就是 6/7/8/16 行混排，看着参差（本次反馈）。
 * ② **宽度按控件分别配置** —— 按钮窄、日期区间宽，因为内容形态不同。
 *
 * 数值是**桌面 48 列制**的列数换算结果（`px = 列数 × 列宽 − 间距`，列宽 = (1440+16)/48）：
 * 按钮 3 列、文本/下拉 5 列、日期选择器 9 列、日期区间 18 列。日期区间必须给到 18 列：
 * 原生日期框有内在最小宽、压不下去，宽度不够就换行，而卡片高度只有 40px → 下端被裁掉，
 * 用户看到的就是“只有开始日期、没有结束日期”（2026-11-10 反馈）。
 * 与 `defaultPageSpan` 的跳列数互为往返（有用例钉住，防两处漂移）。
 */
export const WIDGET_DEFAULT_HEIGHT = 40;
/** 内容不能被压成一条的控件的默认高（其余控件沿用 WIDGET_DEFAULT_HEIGHT）。
 * 决策建议卡要装命中路径 + 建议正文 + 依据表，沿用 40px 就是“只看到一行字”。 */
export const WIDGET_DEFAULT_HEIGHT_BY_TYPE: Record<string, number> = { widget_decision: 220 };
/** `widget_*` 里的**内容型**控件：不是一行表单控件，因此不参与「同一排控件上下对齐」
 * 的高度基线（见 dashboardParamAssembly 用例）。新增成员必须同时在
 * `WIDGET_DEFAULT_HEIGHT_BY_TYPE` 登记高度，否则它会悄悄漂回 40px。 */
export const CONTENT_WIDGET_TYPES = Object.keys(WIDGET_DEFAULT_HEIGHT_BY_TYPE);
export const WIDGET_DEFAULT_WIDTH: Record<string, number> = {
  widget_search: 75,        // 3 列
  widget_reset: 75,         // 3 列
  widget_export: 75,        // 3 列
  widget_label: 105,        // 4 列
  widget_text: 135,         // 5 列
  widget_number: 135,       // 5 列
  widget_select: 135,       // 5 列
  widget_multi_select: 135, // 5 列
  widget_decision: 375,     // 14 列（一条建议 + 依据表不至于挤成一堆）
  widget_date: 257,         // 9 列（单个日期 + 预设下拉）
  widget_daterange: 530,    // 18 列（起止两个原生日期框 + 预设下拉）
};

/**
 * 自然尺寸：生成默认布局时用的**紧凑起点**，不是下限。
 *
 * 自动布局（从未被手动放置过的控件）会用它；用户一旦手动放置，以显式位置为准。
 * 只用于让“没碰过”的控件一开始就不臃肿，不影响任何人把它拖大或拖小。
 */
export function naturalSizeOf(chartType?: string): { w: number; h: number } {
  if (!chartType || !chartType.startsWith('widget_')) return DEFAULT_CHART_SIZE;
  // 未知控件类型不编新尺寸：按最宽的可输入控件给，宁可宽一点也不把内容裁掉
  return { w: WIDGET_DEFAULT_WIDTH[chartType] ?? WIDGET_DEFAULT_WIDTH.widget_daterange,
    h: WIDGET_DEFAULT_HEIGHT_BY_TYPE[chartType] ?? WIDGET_DEFAULT_HEIGHT };
}

/**
 * 内容不可压缩控件的**可读下限**（低于此宽就会“只展示一半”，不是拖小一点的代价）。
 * 不当硬下限用（下限依旧交给人控制，见 `minSizeOf`），只用于编辑态显式提醒 + 一键补宽。
 */
export const MIN_READABLE_WIDTH: Record<string, number> = { widget_daterange: 420, widget_date: 200 };
export const minReadableWidth = (chartType?: string): number => MIN_READABLE_WIDTH[chartType || ''] || 0;

export function chartRect(chart: { position?: Partial<Rect>; chart_type?: string }): Rect {
  const widget = chart.chart_type?.startsWith('widget_');
  const p = chart.position || {};
  const natural = widget ? naturalSizeOf(chart.chart_type) : DEFAULT_CHART_SIZE;
  // 只做「非法值回落」，不再把已存的合法小尺寸抬到下限：历史/导入/API 写入的小尺寸控件必须保持原样，
  // 尺寸下限统一由交互层（minSizeOf）把关，否则任何途径都改不小。
  return { x: Math.max(0, finite(p.x, 0)), y: Math.max(0, finite(p.y, 0)),
    w: positive(p.w, natural.w), h: positive(p.h, natural.h) };
}
export function getCanvas(filters: any = {}, charts: Pick<DashboardChart, 'position'>[] = []) {
  const c = filters?.design?.canvas || {};
  const positions = charts.map(chartRect);
  return {
    width: Math.max(320, finite(c.width, 1920), ...positions.map(p => p.x + p.w)),
    height: Math.max(180, finite(c.height, 1080), ...positions.map(p => p.y + p.h)),
    gridSize: Math.max(1, finite(c.gridSize, 20)),
  };
}
export function applyScreenComponent(filters: any = {}, c: VisComponent) {
  const slot = COMPONENT_SLOT[c.category];
  if (!slot) return filters;
  const snapshots = { ...filters.design?.componentSnapshots, [slot]: snapshotComponent(c) };
  const design = { ...filters.design, version: 1, canvas: { ...getCanvas(filters), ...filters.design?.canvas }, componentSnapshots: snapshots };
  if (c.category === 'theme_pack') design.themePack = c.code;
  return { ...filters, components: c.category === 'theme_pack' ? filters.components : { ...filters.components, [slot]: c.code }, design };
}
/**
 * 摘除板上挂载的某类字模（清引用 + 清快照 + 清板级差量）。
 *
 * 只删 `components[slot]` 而留着快照，解析口会按快照继续生效 —— 那就是「摘了但没摘掉」。
 * 动效预设的「不挂载」入口用它，其他板级字模取消挂载同样适用。
 */
export function removeScreenComponent(filters: any = {}, category: VisCategory) {
  const slot = COMPONENT_SLOT[category];
  if (!slot) return filters;
  const components = { ...filters.components };
  delete components[slot];
  let design: Record<string, any> | undefined = filters.design;
  if (design) {
    const snapshots = { ...design.componentSnapshots };
    delete snapshots[slot];
    design = { ...design, componentSnapshots: snapshots };
    delete design.motionOverride;
  }
  return { ...filters, components, ...(design ? { design } : {}) };
}
/**
 * 字模适用类型：`chart_type` 为空 = 不限；支持逗号分隔多类型（如按钮族 widget_search,widget_reset,widget_export）。
 * 历史缺陷：seed 登记了 `widget_input` / `widget_button` 两个**不存在的类型名**，
 * compatible 永远为 false，字模在管理页看得到、在编辑器永远挂不上（空承诺）。
 */
export function appliesToType(c: Pick<VisComponent, 'chart_type'>, chartType: string) {
  const types = (c.chart_type || '').split(',').map(s => s.trim()).filter(Boolean);
  return !types.length || types.includes(chartType);
}
export function compatible(c: VisComponent, chartType: string) {
  // 动效预设只给板级挂：单图挂它会出现「板上 + 单图」两套动效口径，而 chart.appear 本应
  // 由 useMotion 统一注入 spec，不是逐图旋钮（见 lib/motion.ts 头部说明）
  if (c.category === 'motion_preset') return false;
  if (c.category === 'kpi_card') return ['big_number', 'big_number_trend', 'statistic', 'text_display'].includes(chartType);
  // 控件类只能挂 widget_style 字模，不能挂 chart_style（两套旋钮命名空间不同，混挂会互相覆盖）
  if (c.category === 'chart_style') return !chartType.startsWith('widget_') && appliesToType(c, chartType);
  if (c.category === 'widget_style') return chartType.startsWith('widget_') && appliesToType(c, chartType);
  return ['decoration_frame', 'color_theme'].includes(c.category);
}
export function applyChartComponent(config: any = {}, c: VisComponent, items: VisComponent[] = []) {
  const slot = COMPONENT_SLOT[c.category];
  if (!slot) return config;
  const next = { ...config };
  const old = resolveComponent(config.vis?.refs?.[slot], config.vis?.snapshots?.[slot], items)?.config || {};
  // 清掉旧字模物化且未被用户改写的字段，查询、映射及显式覆盖原样保留。
  for (const [key, value] of Object.entries(visualConfig(old))) {
    if (JSON.stringify(next[key]) === JSON.stringify(value)) delete next[key];
  }
  next.vis = { ...config.vis, version: 1,
    refs: { ...config.vis?.refs, [slot]: c.code },
    snapshots: { ...config.vis?.snapshots, [slot]: snapshotComponent(c) } };
  return next;
}
export function resolveDashboardDesign(filters: any = {}, items: VisComponent[] = [], opts?: { theme?: string }) {
  const refs = filters.components || {};
  const snapshots = filters.design?.componentSnapshots || {};
  const styles: Record<string, any> = {};
  const missing: string[] = [];
  for (const slot of new Set([...Object.keys(refs), ...Object.keys(snapshots)])) {
    styles[slot] = resolveComponent(refs[slot], snapshots[slot], items);
    if (!styles[slot] && refs[slot]) missing.push(String(refs[slot]));
  }
  // 主题包: 显式引用/快照优先; 无显式设计时跟随用户全局主题(内存回退, 不落库)。
  const packRef = filters.design?.themePack || refs.themePack;
  const snap = snapshots.themePack;
  const validSnapshot = snap?.version === 1 && snap.category === 'theme_pack' && snap.style_config;
  const component = items.find(c => c.category === 'theme_pack' && (c.code === packRef || String(c.id) === String(packRef)));
  let pack: Record<string, any> | undefined;
  if (packRef || validSnapshot) {
    // 与 resolveComponent 同口径：库优先，只有字模下架/缺失才回退快照（早期残缺色板快照不再遮蔽完整定义）
    const raw = component?.style_config || (validSnapshot ? snap.style_config : undefined);
    pack = raw ? sanitizePack(raw) : undefined;
    if (!pack && packRef) missing.push(String(packRef));
  } else {
    const comp = themePackFor(opts?.theme, items);
    pack = comp ? sanitizePack(comp.style_config) : undefined;
  }
  const theme = { ...pick(pack, ['mode', 'palette', 'viewBg', 'popoverBg', 'textColor', 'subTextColor', 'gridColor']),
    ...styles.colorTheme, ...sanitizeStyle(filters.theme || {}) };
  const legacy = filters.theme || {};
  const lc = legacy.card || {};
  const legacyCard = toCardStyle({ ...lc, cardBg: lc.cardBg || lc.background,
    cardBorder: lc.cardBorder || (lc.borderColor ? `1px solid ${lc.borderColor}` : undefined),
    glow: lc.glow || lc.boxShadow, labelColor: lc.labelColor || lc.textColor,
    showUnderline: lc.showUnderline ?? lc.titleDivider, underlineColor: lc.underlineColor || lc.titleDividerColor,
    titleBarBg: legacy.header?.gradient, titleColor: legacy.title?.color || legacy.header?.color });
  const card = { ...pack?.card, ...pack?.decoration, ...toCardStyle(styles.cardStyle?.config), ...toCardStyle(styles.decoration?.config), ...legacyCard };
  const background = { ...pack?.background, ...styles.background, ...pick({ ...legacy, backgroundColor: legacy.backgroundColor || legacy.background }, ['backgroundColor', 'backgroundImage', 'backgroundSize', 'overlay']),
    ...pick(filters.design?.canvas, ['backgroundColor', 'backgroundImage', 'backgroundSize', 'overlay']) };
  return { visual: theme as LocalVisual, card, background, missing, pack };
}
export function resolveChartDesign(config: any = {}, screen: ReturnType<typeof resolveDashboardDesign>, items: VisComponent[], chartType = '') {
  const packChart = { ...screen.pack?.charts?.default, ...screen.pack?.charts?.[chartType] };
  const packWidget = { ...screen.pack?.widgets?.default, ...screen.pack?.widgets?.[chartType] };
  let inherited: Record<string, any> = { ...packChart, ...screen.card };
  // 控件字模（widget_style）单独累积：优先级 主题包 widgets < 控件字模 < 图表显式 widgetStyle
  let componentWidget: Record<string, any> = {};
  let visual = { ...screen.visual };
  const refs = config.vis?.refs || {};
  const snapshots = config.vis?.snapshots || {};
  const missing: string[] = [];
  for (const slot of new Set([...Object.keys(refs), ...Object.keys(snapshots)])) {
    const style = resolveComponent(refs[slot], snapshots[slot], items);
    if (!style && refs[slot]) missing.push(String(refs[slot]));
    if (slot === 'widgetStyle') { componentWidget = { ...componentWidget, ...(style?.widgetStyle || {}) }; continue; }
    inherited = { ...inherited, ...(['cardStyle', 'decoration'].includes(slot) ? toCardStyle(style?.config) : style?.config) };
    if (slot === 'colorTheme' && style) visual = { ...visual, ...style };
  }
  const overrides = { ...config };
  for (const key of VISUAL_KEYS) if (overrides[key] === '' || (Array.isArray(overrides[key]) && !overrides[key].length)) delete overrides[key];
  const merged = { ...inherited, ...overrides, axisStyle: { ...inherited.axisStyle, ...overrides.axisStyle },
    ...(chartType.startsWith('widget_') ? { widgetStyle: { ...packWidget, ...componentWidget, ...overrides.widgetStyle } } : {}) };
  if (merged.colorScheme?.length) visual.palette = merged.colorScheme;
  if (merged.axisStyle?.gridColor || merged.gridColor) visual.gridColor = merged.axisStyle?.gridColor || merged.gridColor;
  return { config: merged, visual, missing, widget: { ...packWidget, ...componentWidget } };
}

/**
 * 画布样式的**内置基线**：仅在主题包没有 `diagrams` 段（存量 tp_* 尚未补配）时使用。
 *
 * 故意不写色值而引用 globals.css 的语义令牌（`hsl(var(--card))` 这类）：
 * 基线只负责“不花屏且跟随主题”，真正的风格统一必须由字模库 `tp_*.diagrams` 承担。
 * 代价是导出独立 SVG / iframe 场景拿不到主文档变量，那一路必须先把令牌解析成实色
 * （见 components/DiagramCanvas 的 resolveDiagramColors）。
 */
export const DEFAULT_DIAGRAM_STYLE: Record<string, any> = {
  nodeFill: 'hsl(var(--card))', nodeStroke: 'hsl(var(--border))', nodeTextColor: 'hsl(var(--foreground))',
  nodeRadius: 10, nodeStrokeWidth: 1, nodePadding: 14, nodeMinWidth: 136, nodeMinHeight: 52,
  nodeShadow: '0 1px 2px hsl(var(--foreground)/0.10)',
  titleFontSize: 14, titleFontWeight: 600, nodeFontSize: 13, labelFontSize: 12, legendFontSize: 12,
  edgeColor: 'hsl(var(--chart-8))', edgeWidth: 1.4, edgeCurvature: 0.5, arrowSize: 7,
  edgeLabelBg: 'hsl(var(--card))', edgeLabelColor: 'hsl(var(--muted-foreground))', edgeLabelFontSize: 11,
  // 编号圆徽用主色 soft 底：与系统 soft badge 同一画法，而不是灰底黑字（跟节点同色就分不清谁是编号）
  badgeBg: 'hsl(var(--primary)/0.10)', badgeColor: 'hsl(var(--primary))', badgeSize: 16,
  laneBg: 'hsl(var(--muted)/0.35)', laneStroke: 'hsl(var(--border))', laneRadius: 10,
  laneTitleColor: 'hsl(var(--muted-foreground))', laneTitleFontSize: 12, lanePadding: 22,
  groupBg: 'hsl(var(--muted)/0.25)', groupStroke: 'hsl(var(--border))',
  groupTextColor: 'hsl(var(--muted-foreground))', groupTitleFontSize: 12,
  background: 'transparent', gridColor: 'hsl(var(--border))', legendColumns: 2,
  // 沿流向要容得下“一条线 + 一个动作标签”，垂直流向只要不贴边：旧值 56/28 直接导致字叠字
  ranksep: 92, nodesep: 40,
  /* 语义档位 = 系统图表色板的既有分工（不是外部抄来的配色）：
     chart-1/primary 入口、chart-3 进行中、chart-5 判定、chart-2 完成、destructive 异常。
     只改描边/文字/形状，底色一律留给 card —— 与看板卡片“白底 + 语义色强调”同一语言。 */
  stateKinds: {
    start: { fill: 'hsl(var(--primary)/0.08)', stroke: 'hsl(var(--primary))', text: 'hsl(var(--primary))', shape: 'pill' },
    normal: { shape: 'rect' },
    decision: { stroke: 'hsl(var(--chart-5))', text: 'hsl(var(--chart-5))', shape: 'diamond' },
    pending: { fill: 'hsl(var(--chart-3)/0.08)', stroke: 'hsl(var(--chart-3))', text: 'hsl(var(--chart-3))', shape: 'rect' },
    terminal: { fill: 'hsl(var(--chart-2)/0.08)', stroke: 'hsl(var(--chart-2))', text: 'hsl(var(--chart-2))', shape: 'pill' },
    error: { fill: 'hsl(var(--destructive)/0.08)', stroke: 'hsl(var(--destructive))', text: 'hsl(var(--destructive))', shape: 'rect' },
  },
};

export interface DiagramStyleInput {
  /** 图型档：主题包可按图型差异配（如时序图字号更小） */
  kind?: string;
  /** 挂载的 diagram_style 字模引用（code 或 id） */
  ref?: unknown;
  snapshot?: VisSnapshot;
  /** 单卡显式覆盖（只接受 DIAGRAM_KEYS 旋钮名，不接受 spec 里的色值） */
  overrides?: Record<string, any>;
}

/**
 * 图形样式解析（唯一入口）：主题包 `diagrams.default` < `diagrams.<kind>` < diagram_style 字模 < 显式覆盖。
 *
 * 与控件样式同一优先级口径（规则 §1：实现只此一处），消费方一律经
 * `hooks/useChartDesign.diagramStyle()`，不得在组件里另拼一套。
 *
 * `source` 是给调用方的诚实记账：主题包缺 `diagrams` 段时回 `baseline`（内置基线），
 * 调用方需据此提示“当前未按字模库主题”，不得静默当成已按主题（规则 §4）。
 */
export function resolveDiagramStyle(
  design: ReturnType<typeof resolveDashboardDesign>,
  items: VisComponent[],
  opts: DiagramStyleInput = {},
): { style: Record<string, any>; missing: string[]; source: 'pack' | 'baseline' } {
  const missing: string[] = [];
  const pack = (design.pack?.diagrams || {}) as Record<string, any>;
  const kind = String(opts.kind || '').trim();
  const layers: Record<string, any>[] = [pack.default || {}, pack[kind] || {}];
  if (opts.ref != null || opts.snapshot) {
    const comp = resolveComponent(opts.ref, opts.snapshot, items);
    if (!comp && opts.ref != null) missing.push(String(opts.ref));
    layers.push(comp?.diagramStyle || {});
  }
  layers.push(sanitizeDiagram(opts.overrides || {}));
  const merged = mergeDiagramTokens(...layers);
  const hasPackTokens = Object.keys(pack).length > 0;
  // 字模库有 diagrams 段时，内置基线只作**逐键兜底**（新字模可以只改配色不改字号阶梯）；
  // 完全没有时整体回落基线并标注来源，供调用方显式提示。
  const style = hasPackTokens ? mergeDiagramTokens(DEFAULT_DIAGRAM_STYLE, merged) : { ...DEFAULT_DIAGRAM_STYLE, ...merged };
  return { style, missing, source: hasPackTokens ? 'pack' : 'baseline' };
}
// 仅在完全没有持久外观时读取旧本机偏好；返回值只用于渲染，不参与保存。
export function legacyCanvasFilters(filters: any = {}) {
  if (filters.design || filters.theme || filters.components) return filters;
  try {
    const editor = localStorage.getItem('dashboard_canvas_bg');
    const screen = JSON.parse(localStorage.getItem('screen_settings') || '{}');
    const carousel = JSON.parse(localStorage.getItem('carousel_settings') || '{}');
    const backgroundColor = editor || screen.bgColor || carousel.backgroundColor;
    const backgroundImage = screen.bgImage || carousel.backgroundImage;
    const theme = pick({ backgroundColor, backgroundImage }, ['backgroundColor', 'backgroundImage']);
    return Object.keys(theme).length ? { ...filters, theme } : filters;
  } catch { return filters; }
}
export function screenToCanvas(point: { x: number; y: number }, rect: { left: number; top: number }, scale: number) {
  return { x: (point.x - rect.left) / scale, y: (point.y - rect.top) / scale };
}
export function clampPosition(point: { x: number; y: number }, size: { w: number; h: number }, canvas: { width: number; height: number }, grid = 20) {
  return {
    x: Math.max(0, Math.min(Math.round(point.x / grid) * grid, canvas.width - size.w)),
    y: Math.max(0, Math.min(Math.round(point.y / grid) * grid, canvas.height - size.h)),
  };
}
export type SnapGuide = { axis: 'x' | 'y'; value: number };
// 吸附阈值以屏幕像素计算；邻居边缘/中心优先，远离吸附点时连续移动。
export function snapCanvasRect(raw: Rect, canvas: { width: number; height: number }, others: Rect[], grid: number,
  scale: number, resize = false, enabled = true, minimum = { w: 200, h: 150 }) {
  const rect = { ...raw };
  const guides: SnapGuide[] = [];
  const tolerance = 6 / Math.max(0.05, scale);
  for (const axis of ['x', 'y'] as const) {
    const size = axis === 'x' ? 'w' : 'h';
    const extent = axis === 'x' ? canvas.width : canvas.height;
    const max = Math.max(0, extent - rect[size]);
    if (!resize) rect[axis] = Math.max(0, Math.min(rect[axis], max));
    else rect[size] = Math.max(minimum[size], Math.min(rect[size], extent - rect[axis]));
    if (!enabled) continue;
    const anchors = resize ? [rect[axis] + rect[size]] : [rect[axis], rect[axis] + rect[size] / 2, rect[axis] + rect[size]];
    const targets = [0, extent / 2, extent, ...others.flatMap(p => [p[axis], p[axis] + p[size] / 2, p[axis] + p[size]])];
    let best: { delta: number; target: number } | undefined;
    for (const anchor of anchors) for (const target of targets) {
      const delta = target - anchor;
      const next = resize ? rect[size] + delta : rect[axis] + delta;
      if (resize ? next < minimum[size] || rect[axis] + next > extent : next < 0 || next > max) continue;
      if (Math.abs(delta) <= tolerance && (!best || Math.abs(delta) < Math.abs(best.delta))) best = { delta, target };
    }
    if (best) {
      rect[resize ? size : axis] += best.delta;
      guides.push({ axis, value: best.target });
    } else if (grid > 0) {
      const value = resize ? rect[axis] + rect[size] : rect[axis];
      const delta = Math.round(value / grid) * grid - value;
      const next = rect[resize ? size : axis] + delta;
      if (Math.abs(delta) <= tolerance && (resize ? next >= minimum[size] && rect[axis] + next <= extent : next >= 0 && next <= max)) {
        rect[resize ? size : axis] = next;
      }
    }
  }
  return { rect, guides };
}
// 整屏切换只移除视觉覆盖；保留查询、字段映射、交互参数及位置。
export function clearChartVisualOverrides(config: any = {}) {
  const next = { ...config };
  for (const key of VISUAL_KEYS) delete next[key];
  if (next.axisStyle) { next.axisStyle = { ...next.axisStyle }; delete next.axisStyle.gridColor; }
  if (next.widgetStyle) {
    next.widgetStyle = { ...next.widgetStyle };
    for (const key of WIDGET_KEYS) delete next.widgetStyle[key];
  }
  delete next.vis;
  return next;
}
export function libraryThemeFilters(filters: any = {}, component?: VisComponent) {
  const next = { ...filters, design: { ...filters.design }, components: { ...filters.components } };
  delete next.theme;
  const snapshots = { ...next.design.componentSnapshots };
  for (const slot of ['background', 'cardStyle', 'decoration', 'colorTheme', 'themePack']) {
    delete next.components[slot]; delete snapshots[slot];
  }
  delete next.design.themePack;
  next.design.componentSnapshots = snapshots;
  next.design.canvas = { ...next.design.canvas };
  for (const key of ['backgroundColor', 'backgroundImage', 'backgroundSize', 'overlay']) delete next.design.canvas[key];
  return component ? applyScreenComponent(next, component) : next;
}
export function isEditingTarget(target: EventTarget | null) {
  return target instanceof Element && !!target.closest('input,textarea,select,button,[contenteditable="true"],.cm-editor,[role="dialog"],[role="alertdialog"]');
}
/** 图层属性（存 config，免建表免迁移）：叠放顺序 / 隐藏 / 锁定 */
export const chartZIndex = (chart?: { config?: Record<string, any> }) =>
  Number.isFinite(chart?.config?.zIndex) ? Number(chart?.config?.zIndex) : 0;
export const isChartHidden = (chart?: { config?: Record<string, any> }) => chart?.config?.hidden === true;
export const isChartLocked = (chart?: { config?: Record<string, any> }) => chart?.config?.locked === true;

export function chartData(chart: any) {
  try {
    const data = typeof chart.data_cache === 'string' ? JSON.parse(chart.data_cache) : chart.data_cache;
    if (Array.isArray(data?.columns) && Array.isArray(data?.rows)) return data;
  } catch { /* 旧缓存损坏时保留卡片 */ }
  return chart.config?.data || { columns: [], rows: [] };
}

/**
 * 表值图每页行数：只有这三档，上限与服务端 `es_pagination.PAGE_SIZE_MAX` 同口径。
 * 放 lib 而不是组件里：发起重查的 store 与渲染分页条的组件必须共用一份算法，
 * 两处各推一套就会出现“按 20 取、按 50 显”的页错位。
 */
export const TABLE_VALUE_PAGE_SIZES = [20, 50, 100];
export const TABLE_VALUE_PAGE_SIZE_MAX = 100;
export const TABLE_VALUE_PAGE_SIZE_DEFAULT = 20;

/** 图表配置 → 生效页大小（档位之外收敛到 100，不放开扫行规模） */
export function pageSizeOf(cfg: Record<string, any> | undefined): number {
  const raw = Math.floor(Number(cfg?.pageSize));
  const n = Number.isFinite(raw) && raw > 0 ? raw : TABLE_VALUE_PAGE_SIZE_DEFAULT;
  return Math.min(n, TABLE_VALUE_PAGE_SIZE_MAX);
}
export const chartDataKey = (data: any) => JSON.stringify(data || {});

// ── 数据页 / 嵌入增强配置（结构化对象，由专用净化器与渲染分支显式消费）──────────
// 不进 VISUAL_KEYS：pick/safeValue 只收标量，对象型键交给通用白名单会被剥掉或丢失结构。

export type FilterBarAlign = 'between' | 'left' | 'center' | 'right';
export type FilterBarWrap = 'wrap' | 'nowrap';

export interface FilterBarConfig {
  enabled: boolean;
  sticky: boolean;
  autoApply: boolean;
  subtitle: string;
  showUpdatedAt: boolean;
  /** 隐藏的参数名：参数定义与取数下发不受影响，只是不在顶部开输入口 */
  hiddenParams: string[];
  /** 参数顺序（按参数名）；未列入的参数保持原相对顺序排在已列项之后 */
  paramOrder: string[];
  /** 以下样式/布局旋钮均可选：缺省值与历史内联/Tailwind 观感完全一致，存量看板零视觉变化 */
  visible?: boolean;
  backgroundColor?: string;
  textColor?: string;
  labelColor?: string;
  borderColor?: string;
  showBorder?: boolean;
  borderRadius?: number;
  paddingX?: number;
  /** 缺省：紧凑栏 10px（py-2.5）、默认参数带 8px（py-2） */
  paddingY?: number;
  controlHeight?: number;
  fontSize?: number;
  gap?: number;
  /** 缺省：各参数控件按类型原宽；设置后统一宽度（px） */
  controlWidth?: number;
  align?: FilterBarAlign;
  wrap?: FilterBarWrap;
  showQueryButton?: boolean;
  showResetButton?: boolean;
  queryLabel?: string;
  resetLabel?: string;
}

/** 经 sanitizeFilterBarConfig / filterBarConfigOf 解析后的完整配置（带默认值，paddingY/controlWidth 除外） */
export interface ResolvedFilterBarConfig extends FilterBarConfig {
  visible: boolean;
  backgroundColor: string;
  textColor: string;
  labelColor: string;
  borderColor: string;
  showBorder: boolean;
  borderRadius: number;
  paddingX: number;
  controlHeight: number;
  fontSize: number;
  gap: number;
  align: FilterBarAlign;
  wrap: FilterBarWrap;
  showQueryButton: boolean;
  showResetButton: boolean;
  queryLabel: string;
  resetLabel: string;
}

const safeCssText = (v: unknown, max: number): string =>
  typeof v === 'string' && v.length <= max && safeString(v) ? v.trim() : '';
const fbNumber = (v: unknown, min: number, max: number, fallback?: number): number | undefined => {
  const n = Number(v);
  if (v === undefined || v === null || v === '' || !Number.isFinite(n)) return fallback;
  return Math.min(max, Math.max(min, Math.round(n)));
};

export function sanitizeFilterBarConfig(raw: any): ResolvedFilterBarConfig {
  const src = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {};
  const text = typeof src.subtitle === 'string' && safeString(src.subtitle) ? src.subtitle.trim().slice(0, 200) : '';
  const names = (v: unknown): string[] => Array.isArray(v)
    ? Array.from(new Set(v.filter((s): s is string => typeof s === 'string' && !!s.trim()).map(s => s.trim()))).slice(0, 100)
    : [];
  const align: FilterBarAlign = ['between', 'left', 'center', 'right'].includes(src.align) ? src.align : 'between';
  const paddingY = fbNumber(src.paddingY, 0, 60);
  const controlWidth = fbNumber(src.controlWidth, 60, 480);
  return {
    enabled: src.enabled === true,
    sticky: src.sticky !== false,
    autoApply: src.autoApply === true,
    subtitle: text,
    showUpdatedAt: src.showUpdatedAt !== false,
    hiddenParams: names(src.hiddenParams),
    paramOrder: names(src.paramOrder),
    visible: src.visible !== false,
    backgroundColor: safeCssText(src.backgroundColor, 300),
    textColor: safeCssText(src.textColor, 120),
    labelColor: safeCssText(src.labelColor, 120),
    borderColor: safeCssText(src.borderColor, 120),
    showBorder: src.showBorder !== false,
    borderRadius: fbNumber(src.borderRadius, 0, 40, 0)!,
    paddingX: fbNumber(src.paddingX, 0, 120, 16)!,
    ...(paddingY !== undefined ? { paddingY } : {}),
    controlHeight: fbNumber(src.controlHeight, 24, 64, 32)!,
    fontSize: fbNumber(src.fontSize, 10, 20, 12)!,
    gap: fbNumber(src.gap, 0, 64, 16)!,
    ...(controlWidth !== undefined ? { controlWidth } : {}),
    align,
    wrap: src.wrap === 'nowrap' ? 'nowrap' : 'wrap',
    showQueryButton: src.showQueryButton !== false,
    showResetButton: src.showResetButton !== false,
    queryLabel: safeCssText(src.queryLabel, 30),
    resetLabel: safeCssText(src.resetLabel, 30),
  };
}

/** 紧凑筛选栏实际渲染的参数行：剔除 hiddenParams，并按 paramOrder 稳定排序（只动顺序与显隐，不改参数值） */
export function filterBarParamRows<T extends { param: { name: string } }>(
  rows: T[], fb: Pick<FilterBarConfig, 'hiddenParams' | 'paramOrder'>,
): T[] {
  const hidden = new Set(fb.hiddenParams || []);
  const visible = rows.filter(r => !hidden.has(r.param.name));
  const order = fb.paramOrder || [];
  if (!order.length) return visible;
  const rank = new Map(order.map((name, i) => [name, i]));
  return visible
    .map((row, idx) => ({ row, idx, pos: rank.get(row.param.name) }))
    .sort((a, b) => {
      const pa = a.pos ?? order.length;
      const pb = b.pos ?? order.length;
      return pa !== pb ? pa - pb : a.idx - b.idx;
    })
    .map(x => x.row);
}

/**
 * 读看板 filters.filterBar；副标题仅在 filterBar 未显式写过 `subtitle` 键时回退 pageHeader.subtitle。
 * 用户在面板里把说明清空（显式写 `subtitle: ''`）后不再被 pageHeader.subtitle 顶回来。
 */
export function filterBarConfigOf(filters: any): ResolvedFilterBarConfig {
  const fb = sanitizeFilterBarConfig(filters?.filterBar);
  const rawFb = filters?.filterBar;
  const hasExplicitSubtitle = !!rawFb && typeof rawFb === 'object' && 'subtitle' in rawFb;
  if (!hasExplicitSubtitle && !fb.subtitle) {
    const sub = filters?.pageHeader?.subtitle;
    if (typeof sub === 'string' && safeString(sub)) fb.subtitle = sub.slice(0, 200);
  }
  return fb;
}

/**
 * 可出现在顶部筛选栏的参数名候选：剔除空名、重名与画布控件已驱动的键，
 * 排序复用 filterBarParamRows（与运行期渲染同源），保留被隐藏项以便重新勾回。
 */
export function filterBarCandidateNames(names: string[], drivenKeys: string[], paramOrder: string[]): string[] {
  const driven = new Set(drivenKeys || []);
  const seen = new Set<string>();
  const unique: string[] = [];
  for (const raw of names || []) {
    const name = String(raw || '').trim();
    if (!name || driven.has(name) || seen.has(name)) continue;
    seen.add(name);
    unique.push(name);
  }
  return filterBarParamRows(unique.map(name => ({ param: { name } })), { hiddenParams: [], paramOrder })
    .map(r => r.param.name);
}

export interface KpiDisplayConfig {
  valueField?: string;
  valueTemplate?: string;
  valueDecimals?: number;
  deltaField?: string;
  deltaLabel?: string;
  deltaUnit?: string;
  deltaDecimals?: number;
  unit?: string;
  captionField?: string;
  captionTemplate?: string;
  caption?: string;
}

const KPI_TEXT_KEYS = ['valueField', 'valueTemplate', 'deltaField', 'deltaLabel', 'deltaUnit', 'unit',
  'captionField', 'captionTemplate', 'caption'] as const;
// KPI 副行模板允许 {value} / {列名} 花括号占位，但禁尖括号与脚本/CSS 注入片段
const safeKpiText = (v: unknown, max: number): string | undefined =>
  typeof v === 'string' && v.length <= max && !/url\s*\(|javascript:|expression\s*\(|[<>;]/i.test(v)
    ? v.trim() : undefined;
const kpiDecimalsOf = (v: unknown): number | undefined => {
  const n = Number(v);
  return v !== undefined && v !== null && v !== '' && Number.isInteger(n) && n >= 0 && n <= 4 ? n : undefined;
};

export function sanitizeKpiConfig(raw: any): KpiDisplayConfig | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const out: KpiDisplayConfig = {};
  for (const key of KPI_TEXT_KEYS) {
    const v = safeKpiText(raw[key], key === 'captionTemplate' || key === 'caption' || key === 'valueTemplate' ? 300 : 120);
    if (v) out[key] = v;
  }
  const valueDecimals = kpiDecimalsOf(raw.valueDecimals);
  const deltaDecimals = kpiDecimalsOf(raw.deltaDecimals);
  if (valueDecimals !== undefined) out.valueDecimals = valueDecimals;
  if (deltaDecimals !== undefined) out.deltaDecimals = deltaDecimals;
  return Object.keys(out).length ? out : undefined;
}

export const kpiConfigOf = (config: any): KpiDisplayConfig | undefined => sanitizeKpiConfig(config?.kpi);

/** KPI 数值展示：已是百分数口径的值（SQL 已乘 100）不再乘 100，只保留合理小数位与千分位 */
function formatKpiValue(v: unknown, signed = false, decimals?: number): string {
  if (v === undefined || v === null || v === '') return '-';
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v);
  if (decimals !== undefined) {
    const body = Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
    if (n < 0) return `-${body}`;
    return signed && n > 0 ? `+${body}` : body;
  }
  const rounded = Math.round(n * 100) / 100;
  const abs = Math.abs(rounded);
  const body = abs.toLocaleString('en-US', {
    minimumFractionDigits: 0,
    maximumFractionDigits: Number.isInteger(rounded) ? 0 : 2,
  });
  if (n < 0) return `-${body}`;
  return signed && n > 0 ? `+${body}` : body;
}

const interpolateKpiText = (tpl: string, row: Record<string, any>, capVal: string): string =>
  tpl.replace(/\{value\}/g, capVal).replace(/\{([^}{]+)\}/g, (_, col: string) => {
    const v = row[col.trim()];
    return v === undefined || v === null ? '' : formatKpiValue(v);
  }).trim();

export interface KpiCardModel {
  hasValue: boolean;
  valueText: string;
  unit: string;
  hasDelta: boolean;
  deltaText: string;
  /** 分段渲染用：带符号数值+单位（如 `+12.3%`）与说明文字（如 `vs previous period`） */
  deltaValueText: string;
  deltaLabelText: string;
  deltaUp: boolean | null;
  hasCaption: boolean;
  captionText: string;
}

/**
 * 首行 KPI 模型：主值（valueField/yCol 或 valueTemplate）+ 单位、可选环比行（deltaField 数值为百分数，带正负号）、
 * 可选副行说明（captionTemplate 优先，支持 {value}=captionField 值与其它 {列名} 插值；否则静态 caption）。
 */
export function kpiCardModel(rows: any[], kpi: KpiDisplayConfig, fallbackValueField = ''): KpiCardModel {
  const row = Array.isArray(rows) && rows.length && rows[0] && typeof rows[0] === 'object' ? rows[0] : null;
  if (!row) {
    return { hasValue: false, valueText: '-', unit: '', hasDelta: false, deltaText: '', deltaValueText: '', deltaLabelText: '', deltaUp: null, hasCaption: false, captionText: '' };
  }
  const field = kpi.valueField || fallbackValueField || '';
  const rawValue = field ? row[field] : undefined;
  const unit = kpi.unit || '';
  const valueText = formatKpiValue(rawValue, false, kpi.valueDecimals);
  const deltaRaw = kpi.deltaField ? row[kpi.deltaField] : undefined;
  const hasDelta = deltaRaw !== undefined && deltaRaw !== null && deltaRaw !== '' && Number.isFinite(Number(deltaRaw));
  const deltaUp = hasDelta ? (Number(deltaRaw) > 0 ? true : Number(deltaRaw) < 0 ? false : null) : null;
  const deltaUnit = kpi.deltaUnit ?? '%';
  const deltaLabel = kpi.deltaLabel ?? 'vs previous period';
  const deltaValueText = hasDelta ? `${formatKpiValue(deltaRaw, true, kpi.deltaDecimals)}${deltaUnit}` : '';
  const deltaLabelText = hasDelta && deltaLabel ? deltaLabel : '';
  const deltaText = hasDelta ? `${deltaValueText}${deltaLabel ? ` ${deltaLabel}` : ''}`.trim() : '';

  let captionText = '';
  if (kpi.captionTemplate) {
    const valueField = kpi.captionField || '';
    const capVal = valueField ? formatKpiValue(row[valueField]) : '';
    captionText = interpolateKpiText(kpi.captionTemplate, row, capVal);
  } else if (kpi.caption) {
    captionText = kpi.caption;
  }
  if (kpi.valueTemplate) {
    const tplVal = interpolateKpiText(kpi.valueTemplate, row, valueText);
    return {
      hasValue: !!tplVal, valueText: tplVal || '-', unit: '',
      hasDelta, deltaText, deltaValueText, deltaLabelText, deltaUp,
      hasCaption: !!captionText, captionText,
    };
  }
  return {
    hasValue: rawValue !== undefined && rawValue !== null && rawValue !== '',
    valueText: rawValue !== undefined && rawValue !== null && rawValue !== '' ? valueText : '-',
    unit: valueText !== '-' ? unit : '',
    hasDelta, deltaText, deltaValueText, deltaLabelText, deltaUp,
    hasCaption: !!captionText, captionText,
  };
}

export type BadgeTone = 'blue' | 'green' | 'amber' | 'red' | 'purple' | 'slate';
/** 业务语义档位别名（success/warn/bad/neutral 语义 → 令牌色档），未知值不猜色 */
const BADGE_TONE_ALIAS: Record<string, BadgeTone> = { good: 'green', warn: 'amber', bad: 'red', neutral: 'slate' };
const canonicalBadgeToneKey = (tone: unknown): unknown =>
  (typeof tone === 'string' && tone in BADGE_TONE_ALIAS ? BADGE_TONE_ALIAS[tone] : tone);
const BADGE_TONE_TOKENS: Record<BadgeTone, string> = {
  blue: '--primary',
  green: '--chart-2',
  amber: '--chart-3',
  red: '--destructive',
  purple: '--chart-5',
  slate: '--muted-foreground',
};

/** 徽标配色：统一取 CSS 主题变量（不写死 hex），浅底/边框用 alpha 派生 */
export function badgeToneStyle(tone: unknown): { color: string; background: string; borderColor: string } {
  const token = BADGE_TONE_TOKENS[(typeof tone === 'string' ? tone : '') as BadgeTone] || BADGE_TONE_TOKENS.slate;
  return {
    color: `hsl(var(${token}))`,
    background: `hsl(var(${token}) / 0.12)`,
    borderColor: `hsl(var(${token}) / 0.35)`,
  };
}

/** 字体旋钮 → CSS font-family：`'display'` / `'sans'` 引用外壳变量，让 shell.vars 改字体即时联动到图表标题与 KPI 值 */
export function fontFamilyValue(v: unknown): string | undefined {
  if (typeof v !== 'string' || !v.trim()) return undefined;
  const s = v.trim();
  if (s === 'display') return "var(--font-display, Sora, 'IBM Plex Sans', ui-sans-serif, sans-serif)";
  if (s === 'sans') return "var(--font-sans, 'IBM Plex Sans', ui-sans-serif, system-ui, sans-serif)";
  if (s === 'mono') return 'var(--font-mono, monospace)';
  return safeString(s) && s.length <= 200 ? s : undefined;
}

/** 药丸徽标配色（参考站 Badge tone 语义）：green=success/15、amber=warning/20+warning-foreground、red=destructive/10、slate=muted */
export function badgePillToneStyle(tone: unknown): { color: string; background: string; borderColor: string } {
  switch (canonicalBadgeToneKey(tone)) {
    case 'green':
      return { color: 'hsl(var(--success, 157 84% 26%))', background: 'hsl(var(--success, 157 84% 26%) / 0.15)', borderColor: 'transparent' };
    case 'amber':
      return { color: 'hsl(var(--warning-foreground, 35 76% 32%))', background: 'hsl(var(--warning, 38 84% 57%) / 0.2)', borderColor: 'transparent' };
    case 'red':
      return { color: 'hsl(var(--destructive))', background: 'hsl(var(--destructive) / 0.1)', borderColor: 'transparent' };
    case 'blue':
      return { color: 'hsl(var(--primary))', background: 'hsl(var(--primary) / 0.12)', borderColor: 'transparent' };
    case 'purple':
      return { color: 'hsl(var(--chart-5))', background: 'hsl(var(--chart-5) / 0.14)', borderColor: 'transparent' };
    case 'slate':
    default:
      return { color: 'hsl(var(--muted-foreground))', background: 'hsl(var(--muted))', borderColor: 'transparent' };
  }
}

const cleanColName = (v: unknown): string =>
  typeof v === 'string' && v.trim() && v.length <= 128 && !/[<>;]/.test(v) ? v.trim() : '';

export function hiddenColumnsOf(config: any): string[] {
  const raw = config?.hiddenColumns;
  if (!Array.isArray(raw)) return [];
  return Array.from(new Set(raw.map(cleanColName).filter(Boolean)));
}

/** 表值图可见列：过滤 hiddenColumns；若全部列被隐藏则回退全量，避免渲染一张 0 列空表 */
export function visibleTableColumns(columns: string[], config: any): string[] {
  const hidden = new Set(hiddenColumnsOf(config));
  if (!hidden.size) return columns;
  const visible = columns.filter(c => !hidden.has(c));
  return visible.length ? visible : columns;
}

export interface BadgeFlagRule {
  field: string; label: string; tone: BadgeTone; targetField?: string;
}
export interface CellBadgeRule {
  field: string; value: string; label: string; tone: BadgeTone;
  /** 前缀匹配（如 'Offline'）：存在时忽略 value 精确相等，徽标可配 useCellValue 显示原单元格文本 */
  prefix?: string;
  /** 动态色档列名：从同行另一列读色档名（good/warn/bad/neutral 或 blue/green/...），未知落 slate */
  toneField?: string;
  /** true 时徽标文本取格式化后的单元格值而非静态 label（用于带日期的动态状态文本） */
  useCellValue?: boolean;
}

const cleanTone = (t: unknown): BadgeTone => {
  const key = canonicalBadgeToneKey(t);
  return (typeof key === 'string' && key in BADGE_TONE_TOKENS ? key : 'blue') as BadgeTone;
};

/** 动态色档列取值：认别名与标准色档，未识别值落 slate（中性灰），不误染成主色 */
export function badgeToneOf(t: unknown): BadgeTone {
  const key = canonicalBadgeToneKey(t);
  return (typeof key === 'string' && key in BADGE_TONE_TOKENS ? key : 'slate') as BadgeTone;
}

export function badgeFlagRulesOf(config: any): BadgeFlagRule[] {
  const raw = config?.badgeFlagColumns;
  if (!Array.isArray(raw)) return [];
  const out: BadgeFlagRule[] = [];
  for (const r of raw.slice(0, 32)) {
    if (!r || typeof r !== 'object') continue;
    const field = cleanColName(r.field);
    const label = typeof r.label === 'string' ? r.label.trim().slice(0, 40) : '';
    if (!field || !label) continue;
    const targetField = cleanColName(r.targetField);
    out.push({ field, label, tone: cleanTone(r.tone), ...(targetField ? { targetField } : {}) });
  }
  return out;
}

export function cellBadgeRulesOf(config: any): CellBadgeRule[] {
  const raw = config?.cellBadges;
  if (!Array.isArray(raw)) return [];
  const out: CellBadgeRule[] = [];
  for (const r of raw.slice(0, 64)) {
    if (!r || typeof r !== 'object') continue;
    const field = cleanColName(r.field);
    if (!field) continue;
    const prefix = typeof r.prefix === 'string' && r.prefix.length > 0 && r.prefix.length <= 128 && !/[<>;]/.test(r.prefix) ? r.prefix : '';
    if (r.value === undefined || r.value === null) {
      if (!prefix) continue;
    }
    const value = r.value === undefined || r.value === null ? '' : String(r.value);
    const label = typeof r.label === 'string' && r.label.trim() ? r.label.trim().slice(0, 80) : value;
    const toneField = cleanColName(r.toneField);
    out.push({
      field, value, label, tone: cleanTone(r.tone),
      ...(prefix ? { prefix } : {}),
      ...(toneField ? { toneField } : {}),
      ...(r.useCellValue === true ? { useCellValue: true } : {}),
    });
  }
  return out;
}

/** 画布内页头（标题 + 导语）净化：仅纯文本，禁 HTML/脚本/超长文本 */
export function sanitizePageHeader(raw: any): { title?: string; intro?: string } | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const out: { title?: string; intro?: string } = {};
  if (typeof raw.title === 'string' && safeString(raw.title) && raw.title.trim()) out.title = raw.title.trim().slice(0, 200);
  if (typeof raw.intro === 'string' && safeString(raw.intro) && raw.intro.trim()) out.intro = raw.intro.trim().slice(0, 500);
  return out.title || out.intro ? out : null;
}

/** 标记列真值判定：1 / true / '1' / 'true' 为真，0 / false / 空为假 */
export function isFlagOn(v: unknown): boolean {
  if (v === true || v === 1) return true;
  if (typeof v === 'string') {
    const s = v.trim().toLowerCase();
    return s === '1' || s === 'true';
  }
  return false;
}

export interface TableRowFilterRule {
  field: string;
  op: 'eq' | 'neq';
  value: string;
}

export function tableRowFiltersOf(config: any): TableRowFilterRule[] {
  const raw = config?.filters;
  if (!Array.isArray(raw)) return [];
  const out: TableRowFilterRule[] = [];
  for (const r of raw.slice(0, 32)) {
    if (!r || typeof r !== 'object') continue;
    const field = cleanColName(r.field);
    if (!field || r.value === undefined || r.value === null || r.value === '') continue;
    out.push({ field, op: r.op === 'neq' ? 'neq' : 'eq', value: String(r.value) });
  }
  return out;
}

/** 表值图行过滤（规则写在 config.filters，与列隐藏/徽标同处消费；字符串化后比较，兼容数值 1 与 '1'） */
export function filterTableRows(rows: any[], config: any): any[] {
  const rules = tableRowFiltersOf(config);
  if (!rules.length || !Array.isArray(rows)) return rows;
  return rows.filter(row => rules.every(r => {
    const cell = row?.[r.field];
    const eq = cell !== undefined && cell !== null && String(cell) === r.value;
    return r.op === 'eq' ? eq : !eq;
  }));
}

const intersects = (a: Rect, b: Rect) => a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
export function applyLayout(charts: DashboardChart[], style: any, canvas: { width: number; height: number }) {
  const grid = sanitizeStyle(style).grid || {};
  const gap = 20, width = canvas.width;
  const positive = (v: any, fallback: number) => typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : fallback;
  const colsOf = (v: any) => Math.min(20, Math.max(1, Math.floor(positive(v, 3))));
  const widgets = charts.filter(c => c.chart_type.startsWith('widget_'));
  const normal = charts.filter(c => !c.chart_type.startsWith('widget_'));
  const positions: Record<number, Rect> = {};
  const occupied: Rect[] = widgets.map(c => c.position || { x: 0, y: 0, w: 300, h: 60 });
  const place = (chart: DashboardChart, rect: Rect) => {
    rect = { x: Math.max(0, Number.isFinite(rect.x) ? rect.x : 0), y: Math.max(0, Number.isFinite(rect.y) ? rect.y : 0), w: Math.min(width, Math.max(100, positive(rect.w, 400))), h: Math.max(80, Math.min(10000, positive(rect.h, 300))) };
    rect.x = Math.min(rect.x, width - rect.w);
    let collision = occupied.find(o => intersects(rect, o));
    while (collision) { rect.y = collision.y + collision.h + gap; collision = occupied.find(o => intersects(rect, o)); }
    occupied.push(rect); positions[chart.id] = rect;
  };
  if (Array.isArray(grid.positions) && grid.positions.length) {
    normal.forEach((c, i) => place(c, grid.positions[i] || { x: gap, y: canvas.height + i * 320, w: width - 2 * gap, h: 300 }));
  } else if (Array.isArray(grid.columns) && grid.columns.length >= 2) {
    const total = grid.columns.slice(0, 2).reduce((n: number, c: any) => n + positive(c.width, 1), 0);
    const primaryW = (width - 3 * gap) * (positive(grid.columns[0].width, 1) / total);
    if (normal[0]) place(normal[0], { x: gap, y: gap, w: primaryW, h: canvas.height - 2 * gap });
    normal.slice(1).forEach((c, i) => place(c, { x: primaryW + 2 * gap, y: gap + i * 320, w: width - primaryW - 3 * gap, h: 300 }));
  } else {
    const kpis = grid.kpiRow ? normal.filter(c => compatible({ category: 'kpi_card' } as VisComponent, c.chart_type)) : [];
    const rest = normal.filter(c => !kpis.includes(c));
    const kpiCount = colsOf(grid.kpiRow?.count || 4);
    const kpiHeight = positive(grid.kpiRow?.height, 180);
    kpis.forEach((c, i) => place(c, { x: gap + i % kpiCount * ((width - gap) / kpiCount),
      y: gap + Math.floor(i / kpiCount) * (kpiHeight + gap),
      w: (width - gap) / kpiCount - gap, h: kpiHeight }));
    let y = kpis.length ? Math.max(...occupied.map(p => p.y + p.h)) + gap : gap;
    let index = 0, row = 0;
    const rowSpecs = Array.isArray(grid.rows) && grid.rows.length ? grid.rows : null;
    const rows = rowSpecs?.length || colsOf(grid.rows || 3);
    const ratios = rowSpecs?.map((r: any) => positive(r.ratio, 1)) || Array(rows).fill(1);
    const totalRatio = ratios.reduce((n: number, r: number) => n + r, 0);
    const availableHeight = Math.max(180 * rows, canvas.height - y - gap * rows);
    while (index < rest.length) {
      const rowSpec = rowSpecs?.[row % rows];
      const cols = colsOf(rowSpec?.cols || grid.cols);
      const height = Math.max(180, availableHeight * ratios[row % rows] / totalRatio);
      for (let col = 0; col < cols && index < rest.length; col++, index++) {
        place(rest[index], { x: gap + col * ((width - gap) / cols), y, w: (width - gap) / cols - gap, h: height });
      }
      y = Math.max(y + height, ...occupied.map(p => p.y + p.h)) + gap; row++;
    }
  }
  return { positions, height: Math.max(canvas.height, ...occupied.map(p => p.y + p.h + gap)) };
}
