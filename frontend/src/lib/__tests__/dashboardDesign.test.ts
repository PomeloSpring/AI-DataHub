import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import {
  applyChartComponent, applyScreenComponent, applyLayout, chartDataKey, clampPosition, COMPONENT_SLOT,
  compatible, getCanvas, resolveChartDesign, resolveComponent, resolveDashboardDesign,
  sanitizeStyle, sanitizePack, screenToCanvas, snapshotComponent, themePackExact, themePackAvailability,
  themePackFor, visualConfig, chartCanvasBackground,
  legacyCanvasFilters, chartRect, minSizeOf, minReadableWidth, naturalSizeOf, snapCanvasRect, clearChartVisualOverrides, libraryThemeFilters, appliesToType,
  TABLE_VALUE_PAGE_SIZES, TABLE_VALUE_PAGE_SIZE_DEFAULT, TABLE_VALUE_PAGE_SIZE_MAX, pageSizeOf,
  filterBarConfigOf, filterBarParamRows, filterBarCandidateNames, kpiConfigOf, kpiCardModel, badgeToneStyle, isFlagOn, hiddenColumnsOf,
  visibleTableColumns, badgeFlagRulesOf, cellBadgeRulesOf, filterTableRows, applyLayout as applyBoardLayout,
} from '../dashboardDesign';
import { CHART_TYPES } from '../../components/DashboardChart';
import { isVisUsable, validateVisResponse } from '../../api/visLibrary';
import { exportChart } from '../../components/DashboardExportImport';
import type { VisComponent } from '../../api/visLibrary';

const comp = (over: Partial<VisComponent>): VisComponent => ({
  id: 1, code: 'c1', name: 'n', category: 'chart_style', chart_type: 'bar',
  style_config: {}, source: 'system', is_builtin: 1, is_active: 1, sort_order: 0, ...over,
});

describe('visLibrary 响应契约', () => {
  it('HTML/非数组视为错误而非空库', () => {
    expect(() => validateVisResponse('<html></html>')).toThrow(/有效 JSON 数组/);
    expect(() => validateVisResponse({})).toThrow(/有效 JSON 数组/);
  });
  it('真实空数组是合法空库', () => expect(validateVisResponse([])).toEqual([]));
});

describe('字模快照与缺失回退', () => {
  it('快照优先于库解析', () => {
    const snap = snapshotComponent(comp({ style_config: { config: { colorScheme: ['#abc'] } } }));
    const lib = [comp({ id: 99, code: 'other', style_config: { config: { colorScheme: ['#def'] } } })];
    expect(resolveComponent('c1', snap, lib)).toEqual({ config: { colorScheme: ['#abc'] } });
  });
  it('库中缺失字模返回 undefined，不使看板消失', () => {
    expect(resolveComponent('gone', undefined, [])).toBeUndefined();
  });
  // 字模是“活字”：管理页改了定义要即时反映到已挂载的看板（ui-vis-library-style.md §3），
  // 不能因为当初存过快照就永久停在旧值上 —— 历史缺陷就是“改了字模只有新看板生效”。
  it('库里有同 code 字模时按最新定义解析（改字模即时生效，不需重挂）', () => {
    const attached = comp({ code: 'cs_live', style_config: { config: { colorScheme: ['#old'] } } });
    const snap = snapshotComponent(attached);
    const edited = comp({ id: 7, code: 'cs_live', style_config: { config: { colorScheme: ['#new'] } } });
    expect(resolveComponent('cs_live', snap, [attached])).toEqual({ config: { colorScheme: ['#old'] } });
    expect(resolveComponent('cs_live', snap, [edited])).toEqual({ config: { colorScheme: ['#new'] } });
  });
  it('主题包改动后存量看板跟随换装', () => {
    const before = pack('tp_tech', { widgets: { default: { textColor: '#111' } } });
    const filters = applyScreenComponent({}, before);
    expect(resolveDashboardDesign(filters, [before]).pack?.widgets?.default?.textColor).toBe('#111');
    const after = pack('tp_tech', { widgets: { default: { textColor: '#999' } } });
    // 看板本身不动（不重存、不重挂），只改字模定义
    expect(resolveDashboardDesign(filters, [after]).pack?.widgets?.default?.textColor).toBe('#999');
  });
  it('sanitizeStyle 丢弃 url()/script 等不安全值', () => {
    const out = sanitizeStyle({ backgroundColor: 'red', backgroundImage: 'url(evil)', palette: ['#fff'] });
    expect(out.backgroundColor).toBe('red');
    expect(out.backgroundImage).toBeUndefined();
    expect(out.palette).toEqual(['#fff']);
  });
});

describe('字模应用不覆盖数据绑定', () => {
  it('applyChartComponent 保留查询字段映射并写入快照', () => {
    const config = { xCol: 'd', yCol: 'v', sqlQuerySafe: 'x', colorScheme: ['#old'] };
    const next = applyChartComponent(config, comp({ code: 'cs', style_config: { config: { colorScheme: ['#new'], gradient: true } } }));
    expect(next.xCol).toBe('d');
    expect(next.yCol).toBe('v');
    expect(next.vis.snapshots.chartStyle.code).toBe('cs');
  });
  it('替换字模时清掉旧字模遗留且未被用户改写的视觉字段', () => {
    const c1 = comp({ code: 'a', style_config: { config: { borderRadius: 6 } } });
    const withA = applyChartComponent({}, c1);
    // 用户未改动 borderRadius(等于旧字模值) → 换成 b 时旧值被移除
    const swapped = applyChartComponent(withA, comp({ code: 'b', style_config: { config: { borderRadius: 2 } } }));
    expect(swapped.borderRadius).toBeUndefined();
  });
  it('用户显式改写过的字段在切换字模时保留', () => {
    const c1 = comp({ code: 'a', style_config: { config: { borderRadius: 6 } } });
    const edited = { ...applyChartComponent({}, c1), borderRadius: 99 };
    const swapped = applyChartComponent(edited, comp({ code: 'b', style_config: { config: {} } }));
    expect(swapped.borderRadius).toBe(99);
  });
});

describe('整屏字模与兼容', () => {
  it('applyScreenComponent 保留 filters 未知字段并落快照', () => {
    const filters = { custom: 1, theme: {} };
    const out = applyScreenComponent(filters, comp({ category: 'screen_background', code: 'bg' }));
    expect(out.custom).toBe(1);
    expect(out.components.background).toBe('bg');
    expect(out.design.componentSnapshots.background.code).toBe('bg');
  });
  it('旧 theme.card 字段映射进新解析', () => {
    const design = resolveDashboardDesign({ theme: { card: { background: '#111', textColor: '#eee' } } }, []);
    expect(design.card.cardBg).toBe('#111');
    expect(design.card.labelColor).toBe('#eee');
  });
  it('缺失字模记入 missing 但保留配置', () => {
    const design = resolveDashboardDesign({ components: { background: 'gone' } }, []);
    expect(design.missing).toContain('gone');
  });
});

describe('单图卡片背景色（cardBg）', () => {
  const pack = comp({ category: 'theme_pack', code: 'tp_t', style_config: {
    mode: 'light', card: { cardBg: '#ffffff', titleColor: '#111111' }, charts: { default: {} },
  } });
  it('本图 cardBg（实色/渐变）覆盖主题卡片底且过白名单；空串释放覆盖回落主题底', () => {
    const screen = resolveDashboardDesign({ design: { themePack: 'tp_t' } }, [pack], { theme: 'light' });
    const grad = 'linear-gradient(135deg, #2563eb 0%, #1e3a8a 100%)';
    const custom = resolveChartDesign({ cardBg: grad, titleColor: '#ffffff' }, screen, [pack], 'big_number_trend');
    expect(custom.config.cardBg).toBe(grad);
    expect(visualConfig(custom.config).cardBg).toBe(grad);
    expect(sanitizeStyle({ config: { cardBg: grad } }).config.cardBg).toBe(grad);
    // 未设置 cardBg 的另一张图不受影响
    expect(resolveChartDesign({}, screen, [pack], 'bar').config.cardBg).toBe('#ffffff');
    // '' 为显式清除协议：回落到主题包卡片底
    expect(resolveChartDesign({ cardBg: '' }, screen, [pack], 'bar').config.cardBg).toBe('#ffffff');
  });
  it('chartCanvasBackground：实色进画布，CSS 渐变返回 transparent 交由外层 CSS background 承载', () => {
    expect(chartCanvasBackground('#123456', '#fff')).toBe('#123456');
    expect(chartCanvasBackground('linear-gradient(135deg, #2563eb, #1e3a8a)', '#fff')).toBe('transparent');
    expect(chartCanvasBackground('', '#f5f7fa')).toBe('#f5f7fa');
    expect(chartCanvasBackground(undefined, '#f5f7fa')).toBe('#f5f7fa');
  });
});

describe('局部主题不污染全局', () => {
  it('colorScheme 仅覆盖该图 visual.palette', () => {
    const screen = resolveDashboardDesign({}, []);
    const r = resolveChartDesign({ colorScheme: ['#123456'] }, screen, []);
    expect(r.visual.palette).toEqual(['#123456']);
    // 整屏 visual 未被修改
    expect(screen.visual.palette).not.toEqual(['#123456']);
  });
});

describe('坐标与缩放', () => {
  it('screenToCanvas 按真实画布边界与缩放换算', () => {
    const p = screenToCanvas({ x: 300, y: 200 }, { left: 100, top: 50 }, 2);
    expect(p).toEqual({ x: 100, y: 75 });
  });
  it('clampPosition 网格吸附并限制边界', () => {
    const p = clampPosition({ x: 33, y: 4990 }, { w: 400, h: 300 }, { width: 1920, height: 1080 }, 20);
    expect(p.x).toBe(40);
    expect(p.y).toBe(1080 - 300);
  });
});

describe('布局模板', () => {
  const charts = (n: number, widget = false) => Array.from({ length: n }, (_, i) => ({
    id: i, chart_type: widget ? 'widget_text' : 'bar', position: { x: 0, y: 0, w: 400, h: 300 },
  })) as any;
  it('kpiRow 顶部指标行 + 下方网格', () => {
    const { positions, height } = applyLayout(charts(3), { grid: { kpiRow: { height: 180, count: 4 }, rows: 1, cols: 3 } }, { width: 1920, height: 1080 });
    expect(Object.keys(positions)).toHaveLength(3);
    expect(height).toBeGreaterThanOrEqual(1080);
  });
  it('columns 左主右辅', () => {
    const { positions } = applyLayout(charts(3), { grid: { columns: [{ width: 1280 }, { width: 640 }] } }, { width: 1920, height: 1080 });
    expect(positions[0].w).toBeGreaterThan(positions[1].w);
  });
  it('均分网格且控件避让', () => {
    const mixed = [...charts(2), ...charts(1, true)];
    mixed[2].id = 100;
    const { positions } = applyLayout(mixed, { grid: { rows: 1, cols: 2 } }, { width: 1920, height: 1080 });
    expect(positions[100]).toBeUndefined();
  });
});

describe('数据刷新与兼容', () => {
  it('chartDataKey 同首行但后续行变化也能识别', () => {
    const a = { columns: ['x'], rows: [[1], [2]] };
    const b = { columns: ['x'], rows: [[1], [999]] };
    expect(chartDataKey(a)).not.toBe(chartDataKey(b));
  });
  it('getCanvas 高度至少包住已有图表且不改坐标', () => {
    const c = getCanvas({}, [{ position: { x: 0, y: 2000, w: 10, h: 100 } } as any]);
    expect(c.height).toBeGreaterThanOrEqual(2100);
  });
  it('compatible 区分图表与控件', () => {
    expect(compatible(comp({ category: 'chart_style', chart_type: 'bar' }), 'bar')).toBe(true);
    expect(compatible(comp({ category: 'chart_style', chart_type: 'bar' }), 'widget_text')).toBe(false);
    expect(compatible(comp({ category: 'kpi_card' }), 'big_number')).toBe(true);
    // 控件样式只挂控件，不能反过来挂到图表上
    expect(compatible(comp({ category: 'widget_style', chart_type: 'widget_select' }), 'widget_select')).toBe(true);
    expect(compatible(comp({ category: 'widget_style', chart_type: 'widget_select' }), 'bar')).toBe(false);
    expect(compatible(comp({ category: 'widget_style', chart_type: null }), 'widget_text')).toBe(true);
  });
  it('chart_type 逗号分隔 = 一套字模盖住多类控件（输入框族 / 按钮族）', () => {
    const inputFamily = comp({ category: 'widget_style', chart_type: 'widget_text,widget_number' });
    expect(compatible(inputFamily, 'widget_text')).toBe(true);
    expect(compatible(inputFamily, 'widget_number')).toBe(true);
    expect(compatible(inputFamily, 'widget_select')).toBe(false);
    expect(appliesToType({ chart_type: ' widget_search , widget_reset ' }, 'widget_reset')).toBe(true);
    // 不存在的类型名永远挂不上（seed 悬空行的根因，现在由下方迁移护栏兜住）
    expect(compatible(comp({ category: 'widget_style', chart_type: 'widget_input' }), 'widget_text')).toBe(false);
  });
});

// 控件样式字模（widget_style）：参数控件（输入框/下拉/搜索按钮…）的统一样式入口。
// 以前只能靠主题包 widgets 段，没有可单独套用的控件字模。
describe('控件样式字模(widget_style)', () => {
  const widgetPack = pack('tp_tech', { widgets: { default: { backgroundColor: '#0f172a', textColor: '#e2e8f0', fontSize: 12 } } });
  const wsComp = comp({ id: 60, code: 'ws_select_as', name: '下拉框·AS', category: 'widget_style', chart_type: 'widget_select',
    style_config: { widgetStyle: { backgroundColor: '#ffffff', height: 32 } } });
  const items = [widgetPack, wsComp];
  const screen = resolveDashboardDesign({}, [widgetPack], { theme: 'tech' });
  const attached = { vis: { refs: { widgetStyle: 'ws_select_as' }, snapshots: { widgetStyle: snapshotComponent(wsComp) } } };

  it('COMPONENT_SLOT 登记 widget_style → widgetStyle（slot 是唯一路由点）', () => {
    expect(COMPONENT_SLOT.widget_style).toBe('widgetStyle');
  });
  it('sanitizeStyle 保留 widgetStyle 段并按 WIDGET_KEYS 白名单裁剪', () => {
    const s = sanitizeStyle({ widgetStyle: { backgroundColor: '#fff', height: 32, sql: 'SELECT 1', paramKey: 'p', xCol: 'x' } });
    expect(s.widgetStyle).toEqual({ backgroundColor: '#fff', height: 32 });
  });
  it('合并优先级：主题包 widgets < 控件字模 < 图表卡显式覆盖', () => {
    const r = resolveChartDesign(attached, screen, items, 'widget_select');
    // 字模赢主题包，但主题包里字模没写的键仍继承
    expect(r.config.widgetStyle).toMatchObject({ backgroundColor: '#ffffff', height: 32, textColor: '#e2e8f0', fontSize: 12 });
    const own = resolveChartDesign({ ...attached, widgetStyle: { height: 40 } }, screen, items, 'widget_select');
    expect(own.config.widgetStyle.height).toBe(40);
    expect(own.config.widgetStyle.backgroundColor).toBe('#ffffff');
  });
  it('控件旋钮不污染图表 config（两个命名空间不相交）', () => {
    const r = resolveChartDesign(attached, screen, items, 'widget_select');
    expect(r.config.backgroundColor).toBeUndefined();
    expect(r.config.height).toBeUndefined();
    expect(r.widget).toMatchObject({ backgroundColor: '#ffffff', height: 32 });
  });
  it('applyChartComponent 挂控件字模只写 widgetStyle 快照，不动查询与参数', () => {
    const next = applyChartComponent({ paramKey: 'region', xCol: 'd' }, wsComp, items);
    expect(next.vis.refs.widgetStyle).toBe('ws_select_as');
    expect(next.paramKey).toBe('region');
    expect(next.xCol).toBe('d');
  });
  it('字模下架后靠快照仍渲染（与其他分类同口径）', () => {
    expect(resolveChartDesign(attached, screen, [], 'widget_select').config.widgetStyle)
      .toMatchObject({ backgroundColor: '#ffffff', height: 32 });
  });
  it('管理页改控件字模 → 已挂载控件即时拿到新值', () => {
    const edited = comp({ id: 60, code: 'ws_select_as', name: '下拉框·AS', category: 'widget_style', chart_type: 'widget_select',
      style_config: { widgetStyle: { backgroundColor: '#123456', height: 44 } } });
    const r = resolveChartDesign(attached, screen, [widgetPack, edited], 'widget_select');
    expect(r.config.widgetStyle).toMatchObject({ backgroundColor: '#123456', height: 44 });
  });
});

describe('面积渐隐旋钮白名单', () => {
  it('areaFade 不被入库即剥（false 也得保留，否则"关掉渐隐"配了等于没配）', () => {
    const out = sanitizeStyle({ config: { areaFade: false, areaOpacity: 0.4, bogus: 1 } });
    expect(out.config).toEqual({ areaFade: false, areaOpacity: 0.4 });
    expect(sanitizeStyle({ config: { areaFade: 0.7 } }).config.areaFade).toBe(0.7);
  });
});

describe('表值图字模旋钮', () => {
  it('headerColor / tableFontSize 已登记白名单（不登记会被入库即剥）', () => {
    const picked = visualConfig({ headerBg: '#F7F8FA', headerColor: '#262626', zebraBg: '#FAFBFC', rowHeight: 32, tableFontSize: 13, sql: 'SELECT 1' });
    expect(picked).toEqual({ headerBg: '#F7F8FA', headerColor: '#262626', zebraBg: '#FAFBFC', rowHeight: 32, tableFontSize: 13 });
  });
});

const pack = (code: string, over: any = {}): VisComponent => comp({
  id: 50, code, name: code, category: 'theme_pack', chart_type: null,
  style_config: {
    mode: 'dark', palette: ['#22d3ee', '#3b82f6'],
    background: { backgroundColor: '#0a1220' },
    card: { cardBg: 'rgba(15,23,42,0.65)', cardBorder: '1px solid rgba(34,211,238,0.35)', borderRadius: 12 },
    charts: { default: { gradient: true, borderRadius: 6 }, bar: { gradient: false, borderRadius: 2 } },
    widgets: { default: { backgroundColor: '#0f172a', textColor: '#e2e8f0', borderRadius: 12 } },
    ...over,
  },
});

describe('主题包(theme_pack)', () => {
  it('sanitizePack 提取 mode/palette/background/card/charts/widgets 并白名单过滤', () => {
    const p = sanitizePack({ mode: 'dark', palette: ['#fff', 'url(x)'], background: { backgroundColor: '#000', evil: 1 },
      card: { cardBg: '#111', sql: 'x' }, charts: { bar: { gradient: true, xCol: 'nope' } }, widgets: { default: { textColor: '#eee', paramKey: 'no' } } });
    expect(p.mode).toBe('dark');
    expect(p.palette).toEqual(['#fff']);
    expect(p.background).toEqual({ backgroundColor: '#000' });
    expect(p.card.cardBg).toBe('#111');
    expect(p.card.sql).toBeUndefined();
    expect(p.charts.bar).toEqual({ gradient: true });
    expect(p.widgets.default).toEqual({ textColor: '#eee' });
  });

  it('themePackFor 按主题 id 映射并回退 datafoundry', () => {
    const items = [pack('tp_tech'), pack('tp_datafoundry')];
    expect(themePackFor('tech', items)?.code).toBe('tp_tech');
    expect(themePackFor('nosuch', items)?.code).toBe('tp_datafoundry');
    expect(themePackFor(undefined, items)).toBeUndefined();
  });

  // 禁用=停用但保留（ui-vis-library-style §1）：主题包不可使用必须一路传到系统主题，
  // 且不得静默换成兜底的 tp_datafoundry（那会出现"外壳还是亮色、图表是另一套配色"的半截状态）
  it('themePackExact 只认精确主题包，不兜底 datafoundry', () => {
    const items = [pack('tp_tech'), pack('tp_datafoundry')];
    expect(themePackExact('tech', items)?.code).toBe('tp_tech');
    expect(themePackExact('light', items)).toBeUndefined();
    expect(themePackExact(undefined, items)).toBeUndefined();
    // 固化当前主题这类写入路径用它：拿不到精确包就置灰，而不是物化别一套包
    expect(themePackFor('light', items)?.code).toBe('tp_datafoundry');
  });

  it('themePackAvailability 分档：在用 / 禁用 / 下架 / 库里没有', () => {
    const usable = pack('tp_light');
    expect(themePackAvailability('light', [usable])).toEqual({ state: 'usable', pack: usable });
    const disabled = { ...usable, is_enabled: 0 };
    const blockedDisabled = themePackAvailability('light', [disabled]);
    expect(blockedDisabled.state).toBe('blocked');
    expect(blockedDisabled.reason).toContain('禁用');
    expect(blockedDisabled.reason).toContain(usable.name);
    const blockedOffline = themePackAvailability('light', [{ ...usable, is_active: 0 }]);
    expect(blockedOffline.state).toBe('blocked');
    expect(blockedOffline.reason).toContain('下架');
    // 库里没有这个包（只存在于 CSS 的主题）= 不改变现状，仍可选
    expect(themePackAvailability('medical', [usable])).toEqual({ state: 'absent' });
  });

  it('isVisUsable：缺列（未跑迁移的存量库）按启用处理', () => {
    expect(isVisUsable({ is_active: 1 })).toBe(true);
    expect(isVisUsable({ is_active: 1, is_enabled: 1 })).toBe(true);
    expect(isVisUsable({ is_active: 1, is_enabled: 0 })).toBe(false);
    expect(isVisUsable({ is_active: 0, is_enabled: 1 })).toBe(false);
  });

  it('无显式设计时跟随用户全局主题(内存回退, 不改 filters)', () => {
    const items = [pack('tp_tech')];
    const d = resolveDashboardDesign({}, items, { theme: 'tech' });
    expect(d.pack?.background?.backgroundColor).toBe('#0a1220');
    expect(d.visual.mode).toBe('dark');
    expect(d.background.backgroundColor).toBe('#0a1220');
    expect(d.card.cardBg).toBe('rgba(15,23,42,0.65)');
  });

  it('显式设计优先于主题回退', () => {
    const items = [pack('tp_tech'), pack('tp_light', { mode: 'light', background: { backgroundColor: '#fff' } })];
    const filters = { design: { version: 1, themePack: 'tp_light' } };
    const d = resolveDashboardDesign(filters, items, { theme: 'tech' });
    expect(d.background.backgroundColor).toBe('#fff');
  });

  it('图表继承主题包 charts[type] 优先于 default，控件继承 widgets', () => {
    const items = [pack('tp_tech')];
    const screen = resolveDashboardDesign({}, items, { theme: 'tech' });
    const bar = resolveChartDesign({}, screen, items, 'bar');
    expect(bar.config.gradient).toBe(false);   // bar 覆盖 default
    expect(bar.config.borderRadius).toBe(2);
    const line = resolveChartDesign({}, screen, items, 'line');
    expect(line.config.gradient).toBe(true);    // 回落 default
    expect(line.widget.textColor).toBe('#e2e8f0');
    // 图表自身显式覆盖仍最高
    const own = resolveChartDesign({ gradient: true, borderRadius: 9 }, screen, items, 'bar');
    expect(own.config.gradient).toBe(true);
    expect(own.config.borderRadius).toBe(9);
  });

  it('applyScreenComponent 对 theme_pack 写入 design.themePack 与快照', () => {
    const f = applyScreenComponent({}, pack('tp_tech'));
    expect(f.design.themePack).toBe('tp_tech');
    expect(f.design.componentSnapshots.themePack.code).toBe('tp_tech');
    expect(f.components?.themePack).toBeUndefined();
  });
});

describe('主题包完整应用回归', () => {
  it('套用、序列化、库下架后仍保留整套图表与控件视觉', () => {
    const applied = applyScreenComponent({}, pack('tp_tech'));
    const screen = resolveDashboardDesign(JSON.parse(JSON.stringify(applied)), [], { theme: 'light' });
    expect(screen.background.backgroundColor).toBe('#0a1220');
    expect(screen.card.cardRadius).toBe(12);
    expect(resolveChartDesign({}, screen, [], 'bar').config.borderRadius).toBe(2);
    expect(resolveChartDesign({}, screen, [], 'widget_text').config.widgetStyle.textColor).toBe('#e2e8f0');
  });
  it('通过真实旧偏好转换链路以及仅有画布尺寸时都跟随全局主题', () => {
    localStorage.removeItem('dashboard_canvas_bg'); localStorage.removeItem('screen_settings'); localStorage.removeItem('carousel_settings');
    const items = [pack('tp_tech'), pack('tp_light', { mode: 'light' })];
    for (const filters of [{}, { theme: {}, components: {}, design: { canvas: { width: 1600 } } }]) {
      expect(resolveDashboardDesign(legacyCanvasFilters(filters), items, { theme: 'tech' }).visual.mode).toBe('dark');
      expect(resolveDashboardDesign(legacyCanvasFilters(filters), items, { theme: 'light' }).visual.mode).toBe('light');
    }
  });
  it('修复旧残缺快照并拒绝错误版本或类别的快照', () => {
    const items = [pack('tp_tech')];
    const filters = { design: { themePack: 'tp_tech', componentSnapshots: { themePack: { version: 1, category: 'theme_pack', style_config: { mode: 'dark' } } } } };
    expect(resolveDashboardDesign(filters, items).background.backgroundColor).toBe('#0a1220');
    filters.design.componentSnapshots.themePack.version = 9;
    expect(resolveDashboardDesign(filters, items).background.backgroundColor).toBe('#0a1220');
  });
  it('按字段合并 default 与具体类型，内部控件收到相同结果', () => {
    const p = pack('tp_tech', { charts: { default: { smooth: true, lineWidth: 3 }, line: { lineWidth: 5 } },
      widgets: { default: { fontSize: 18, textColor: '#fff' }, widget_text: { borderRadius: 4 } } });
    const screen = resolveDashboardDesign({}, [p], { theme: 'tech' });
    expect(resolveChartDesign({}, screen, [], 'line').config).toMatchObject({ smooth: true, lineWidth: 5 });
    expect(resolveChartDesign({ widgetStyle: { fontSize: 20 }, paramKey: 'region' }, screen, [], 'widget_text').config)
      .toMatchObject({ paramKey: 'region', widgetStyle: { fontSize: 20, textColor: '#fff', borderRadius: 4 } });
  });
  it('整屏切换不修改查询、参数、布局与原对象', () => {
    const config = { xCol: 'date', yCol: 'value', countSql: 'SELECT 1', paramKey: 'region', colorScheme: ['#old'],
      widgetStyle: { textColor: '#old' }, axisStyle: { gridColor: '#old', title: 'value' }, vis: { refs: { chartStyle: 'old' } } };
    const filters = { pageParams: [{ name: 'region' }], theme: { background: '#old' }, design: { canvas: { width: 1920, backgroundColor: '#old' } } };
    const clean = clearChartVisualOverrides(config);
    expect(clean).toMatchObject({ xCol: 'date', yCol: 'value', countSql: 'SELECT 1', paramKey: 'region', axisStyle: { title: 'value' } });
    expect(clean.colorScheme).toBeUndefined(); expect(clean.vis).toBeUndefined();
    expect(config.widgetStyle.textColor).toBe('#old');
    const next = libraryThemeFilters(filters);
    expect(next.pageParams).toEqual(filters.pageParams);
    expect(next.design.canvas).toEqual({ width: 1920 });
    expect(filters.design.canvas.backgroundColor).toBe('#old');
  });
  it('空或非法色板不覆盖类型安全约束', () => {
    expect(sanitizePack({ palette: 'red' }).palette).toBeUndefined();
    expect(sanitizePack({ palette: [123, '#fff', 'url(x)'] }).palette).toEqual(['#fff']);
  });
});

describe('画布吸附与防塌陷', () => {
  const canvas = { width: 1920, height: 1080 };
  it('非法尺寸回落默认值且不回写旧位置，合法小尺寸原样保留', () => {
    const chart = { chart_type: 'bar', position: { x: NaN, y: 20, w: 0, h: -1 } };
    expect(chartRect(chart)).toEqual({ x: 0, y: 20, w: 400, h: 300 });
    expect(chart.position.h).toBe(-1);
    expect(getCanvas({ design: { canvas: { width: 1, height: NaN, gridSize: 0 } } }, [chart])).toEqual({ width: 400, height: 1080, gridSize: 1 });
  });
  it('不设尺寸下限：由人主动控制；自然尺寸只作为默认起点', () => {
    const tiny = { chart_type: 'widget_search', position: { x: 10, y: 20, w: 24, h: 8 } };
    expect(chartRect(tiny)).toEqual({ x: 10, y: 20, w: 24, h: 8 });
    // 下限退到 1×1：只防塌陷成 0/负，多小都由人决定
    for (const type of ['widget_search', 'widget_daterange', 'widget_label', 'bar', undefined]) {
      expect(minSizeOf(type)).toEqual({ w: 1, h: 1 });
    }
    // 自然尺寸以「设备数据流」看板为基准：高度统一（同一排控件上下对齐），宽度按控件类型给
    expect(naturalSizeOf('widget_search')).toEqual({ w: 75, h: 40 });
    expect(naturalSizeOf('widget_daterange')).toEqual({ w: 530, h: 40 });
    expect(naturalSizeOf('widget_date')).toEqual({ w: 257, h: 40 });
    expect(naturalSizeOf('widget_select')).toEqual({ w: 135, h: 40 });
    expect(naturalSizeOf('widget_text')).toEqual({ w: 135, h: 40 });
    // 全部参数控件高度一致（旧口径按类型给 24/28/32/64，落网格就是 6/7/8/16 行混排）
    for (const type of ['widget_text', 'widget_select', 'widget_daterange', 'widget_search', 'widget_label']) {
      expect(naturalSizeOf(type).h, type).toBe(40);
    }
    expect(naturalSizeOf('bar')).toEqual({ w: 400, h: 300 });
    // 内容不可压缩控件另有可读下限（只用于编辑态提醒与一键补宽，不做硬下限）
    expect(minReadableWidth('widget_daterange')).toBe(420);
    expect(minReadableWidth('widget_date')).toBe(200);
    expect(minReadableWidth('widget_text')).toBe(0);
    expect(minReadableWidth('bar')).toBe(0);
  });
  it('控件紧凑旋钮通过 WIDGET_KEYS 白名单，入库不被剥', () => {
    const pack = sanitizePack({ widgets: { widget_text: { lineHeight: 18, height: 24, gap: 2, labelWidth: 64, fontSize: 11, bogus: 1 } } });
    expect(pack.widgets.widget_text).toEqual({ lineHeight: 18, height: 24, gap: 2, labelWidth: 64, fontSize: 11 });
  });
  it('邻居边缘优先于网格，反馈实际对齐线', () => {
    const result = snapCanvasRect({ x: 198, y: 213, w: 400, h: 300 }, canvas, [{ x: 203, y: 711, w: 410, h: 200 }], 20, 1);
    expect(result.rect.x).toBe(203);
    expect(result.rect.y).toBe(213);
    expect(result.guides).toContainEqual({ axis: 'x', value: 203 });
  });
  it('支持居中与画布边缘吸附', () => {
    const result = snapCanvasRect({ x: 758, y: 778, w: 400, h: 300 }, canvas, [], 20, 1);
    expect(result.rect).toMatchObject({ x: 760, y: 780 });
    expect(result.guides).toEqual([{ axis: 'x', value: 960 }, { axis: 'y', value: 1080 }]);
  });
  it('缩放下使用屏幕阈值，Alt 禁用时仍约束边界', () => {
    const raw = { x: 190, y: 213, w: 400, h: 300 };
    const others = [{ x: 200, y: 710, w: 410, h: 200 }];
    expect(snapCanvasRect(raw, canvas, others, 20, 0.5).rect.x).toBe(200);
    expect(snapCanvasRect(raw, canvas, others, 20, 2).rect.x).toBe(190);
    expect(snapCanvasRect(raw, canvas, others, 20, 0.5, false, false).rect.x).toBe(190);
    expect(snapCanvasRect({ ...raw, x: -100, y: 2000 }, canvas, others, 20, 1, false, false).rect).toMatchObject({ x: 0, y: 780 });
  });
  it('缩放吸附右下边缘并遵守最小尺寸与画布范围', () => {
    expect(snapCanvasRect({ x: 100, y: 100, w: 397, h: 297 }, canvas, [], 20, 1, true).rect).toMatchObject({ w: 400, h: 300 });
    expect(snapCanvasRect({ x: 100, y: 100, w: -20, h: 10 }, canvas, [], 20, 1, true).rect).toMatchObject({ w: 200, h: 150 });
    expect(snapCanvasRect({ x: 100, y: 100, w: 9999, h: 9999 }, canvas, [], 20, 1, true).rect).toMatchObject({ w: 1820, h: 980 });
    expect(snapCanvasRect({ x: 100, y: 100, w: 2, h: 2 }, canvas, [], 20, 1, true, true, { w: 100, h: 36 }).rect.h).toBeGreaterThanOrEqual(36);
  });
});

describe('导出不泄露语义 SQL', () => {
  it('语义图表导出保留声明式查询并剥离任何 sql 字段', () => {
    const out: any = exportChart({ name: 't', chart_type: 'bar', query_source: 'semantic', semantic_query: { object: 'x' },
      sql_query: 'SELECT secret', config: { countSql: 'SELECT c', nested: { sql: 'x' } }, position: {}, source_type: 'template' });
    expect(out.sql_query).toBeUndefined();
    expect(out.semantic_query).toEqual({ object: 'x' });
    expect(JSON.stringify(out.config)).not.toMatch(/secret|countSql|"sql"/i);
  });
  it('人工 raw_sql 图表导出带走口径并标 needs_migration（通道已下线，导入侧显式提醒）', () => {
    const out: any = exportChart({ name: 't', chart_type: 'bar', query_source: 'raw_sql', sql_query: 'SELECT 1', config: {}, position: {}, source_type: 'query' });
    expect(out.sql_query).toBe('SELECT 1');
    expect(out.needs_migration).toBe(true);
  });
  it('raw 图表只剥内部/临时键：退役分页旋钮不再随导出流转，pageSize 保留', () => {
    const out: any = exportChart({ name: 't', chart_type: 'table_value', query_source: 'raw_sql', sql_query: 'SELECT 1',
      config: { countSql: 'SELECT COUNT(*) FROM t', sql: 'SELECT stale', previewData: { rows: [] }, demoSql: 'SELECT demo',
        enableServerPagination: true, pageLimit: 50, maxRows: 5000, pageSize: 50 },
      position: {}, source_type: 'query' });
    // 行总数现在由服务端从数据集编译产物算，前端不再递交也不导出统计语句
    expect(out.config.countSql).toBeUndefined();
    // 表值图恒定真分页：旧三旋钮（是否分页/页大小/前端行上限）已下线，
    // 带走它们等于向导入方复述一个不再存在的开关（no-silent-degradation）
    expect(out.config.enableServerPagination).toBeUndefined();
    expect(out.config.pageLimit).toBeUndefined();
    expect(out.config.maxRows).toBeUndefined();
    // 唯一保留的分页旋钮：每页行数（20/50/100）
    expect(out.config.pageSize).toBe(50);
    expect(out.config.sql).toBeUndefined();
    expect(out.config.previewData).toBeUndefined();
    expect(out.config.demoSql).toBeUndefined();
  });
  it('示例图表带走 sample（导入即见效果），真实图表不带数据行', () => {
    const demo: any = exportChart({ name: 't', chart_type: 'bar', query_source: 'raw_sql', sql_query: 'SELECT demo',
      config: { demoData: true, demoSql: 'SELECT demo' }, data_cache: JSON.stringify({ columns: ['a'], rows: [{ a: 1 }] }), position: {}, source_type: 'template' });
    expect(demo.sample).toEqual({ columns: ['a'], rows: [{ a: 1 }] });
    expect(demo.config.demoData).toBe(true);
    expect(demo.config.demoSql).toBeUndefined();
    const real: any = exportChart({ name: 't', chart_type: 'bar', query_source: 'raw_sql', sql_query: 'SELECT 1',
      config: {}, data_cache: JSON.stringify({ columns: ['a'], rows: [{ a: '机密' }] }), position: {}, source_type: 'query' });
    expect(real.sample).toBeUndefined();
    expect(JSON.stringify(real)).not.toMatch(/机密|data_cache/);
  });
  it('visualConfig 只提取白名单视觉键', () => {
    const v = visualConfig({ colorScheme: ['#1'], sqlQuerySafe: 'nope', xCol: 'd', axisStyle: { gridColor: '#000', other: 1 } });
    expect(v.colorScheme).toEqual(['#1']);
    expect(v.xCol).toBeUndefined();
    expect(v.axisStyle).toEqual({ gridColor: '#000' });
  });
});

describe('AS 风格主题包与前端白名单对齐', () => {
  // ui-vis-library-style.md §2：字模存了的样式键必须不被剥。本用例直接读迁移 SQL，
  // 把入库的 style_config 逐键过一遍 sanitizePack/visualConfig，防“入库即剥”这类隐形缺陷。
  const SQL = path.resolve(__dirname, '..', '..', '..', '..', 'docker', 'mysql', 'as_style_theme_migration.sql');
  const packs = () => {
    const lines = fs.readFileSync(SQL, 'utf8').split('\n').filter(l => l.includes("'{\"mode\""));
    return lines.map(l => JSON.parse(/'(\{.*\})'/.exec(l)![1]));
  };

  it('迁移里的 AS 包非空且带柱顶帽/渐隐/字模旋钮', () => {
    const items = packs();
    expect(items.length).toBeGreaterThanOrEqual(3);
    expect(items.every(p => p.charts?.default?.barCap && p.charts?.default?.barFade && p.charts?.default?.axisLabelSize)).toBe(true);
  });

  it('charts/card/widgets 的每个键都能过白名单（不被剥）', () => {
    for (const p of packs()) {
      for (const [type, cfg] of Object.entries<any>(p.charts || {})) {
        expect(visualConfig(cfg), `charts.${type} 被白名单剥键`).toEqual(cfg);
      }
      const kept = sanitizePack(p);
      for (const key of Object.keys(p.card || {})) expect(kept.card, `card.${key} 被剥`).toHaveProperty(key);
      for (const key of Object.keys(p.background || {})) expect(kept.background, `background.${key} 被剥`).toHaveProperty(key);
      expect(kept.widgets?.default ?? {}, 'widgets.default 被剥').toEqual(p.widgets?.default ?? {});
      expect(kept.palette).toEqual(p.palette);
    }
  });

  it('亮/暗包与主题 id 反查口径一致（tp_light/tp_dark 才能被 themePackFor 命中）', () => {
    const items = packs();
    const light = items.find(p => p.mode === 'light')!;
    const dark = items.find(p => p.mode === 'dark')!;
    expect(light && dark).toBeTruthy();
    expect(dark.card.cardBg).toBe('#1D2229');   // 素材 dark surface
    expect(light.card.cardBg).toBe('#ffffff');  // 素材 light surface
    expect(light.palette[0]).toBe('#0037CB');   // design-service 主色
    expect(dark.palette[0]).toBe('#809BE5');
  });
});

// 迁移入库的字模键必须能过白名单（ui-vis-library-style.md §2「入库即剥」隐形缺陷的直接防线）：
// 本批新增表值图样式与控件样式分类，两者都走 sanitize 裁剪，漏登记就是“选了没反应”。
describe('字模迁移与白名单对齐（表值图 + 控件样式）', () => {
  const SQL = path.resolve(__dirname, '..', '..', '..', '..', 'docker', 'mysql', 'vis_library_widget_style_migration.sql');
  const rows = () => fs.readFileSync(SQL, 'utf8').split('\n')
    .filter(l => l.includes("'{\"config\"") || l.includes("'{\"widgetStyle\""))
    .map(l => JSON.parse(/'(\{.*\})'/.exec(l)![1]));
  // 迁移行里的 (code, name, category, chart_type, ...) 元组：chart_type 必须真实存在
  // split(/\r?\n/)：Windows 检出（core.autocrlf=true）是 CRLF，split('\n') 会残留 \r
  // 让 ",$ 锚点永不命中，解析出 0 行 —— 护栏静默失效
  const declared = () => fs.readFileSync(SQL, 'utf8').split(/\r?\n/)
    .map(l => /^\s*\('(\w+)',\s*'[^']*',\s*'(\w+)',\s*(?:NULL|'([^']*)'),$/.exec(l))
    .filter(Boolean)
    .map(m => ({ code: m![1]!, category: m![2]!, chartType: m![3] || '' }));

  it('迁移含 2 套表值图样式 + 9 套控件样式', () => {
    const items = rows();
    expect(items.filter(r => r.config)).toHaveLength(2);
    expect(items.filter(r => r.widgetStyle)).toHaveLength(9);
  });
  it('表值图样式的每个键都过 visualConfig 白名单', () => {
    for (const r of rows().filter(x => x.config)) expect(visualConfig(r.config), '表值图字模键被剥').toEqual(r.config);
  });
  it('控件样式的每个键都过 WIDGET_KEYS 白名单', () => {
    for (const r of rows().filter(x => x.widgetStyle))
      expect(sanitizeStyle(r).widgetStyle, '控件字模键被剥').toEqual(r.widgetStyle);
  });
  // 历史缺陷：seed 写了 widget_input / widget_button 两个不存在的类型名，
  // 字模在管理页看得见、在编辑器永远挂不上（compatible 永为 false）—— 空承诺。
  it('迁移里的类型名必须都真实存在（不得悬空 chart_type）', () => {
    const known = new Set(CHART_TYPES.map(t => t.value));
    const rowsOf = declared();
    expect(rowsOf.length, '没解析到迁移行，护栏失效').toBeGreaterThanOrEqual(11);
    const dead = rowsOf.flatMap(r => (r.chartType || '').split(',').map(s => s.trim()).filter(Boolean)
      .filter(t => !known.has(t)).map(t => `${r.code} → ${t}`));
    expect(dead, `悬空 chart_type: ${dead.join(', ')}`).toEqual([]);
    // 控件字模只得指向控件，图表字模只得指向非控件
    for (const r of rowsOf) {
      const types = (r.chartType || '').split(',').map(s => s.trim()).filter(Boolean);
      if (r.category === 'widget_style') for (const t of types) expect(t.startsWith('widget_'), `${r.code} 指向非控件 ${t}`).toBe(true);
      if (r.category === 'chart_style') for (const t of types) expect(t.startsWith('widget_'), `${r.code} 指向控件 ${t}`).toBe(false);
    }
  });
});

// 表值图分页口径收口（2026-11-11）：档位只有 20/50/100，上限 100 在 lib 层把一次
// （store 发起重查与组件渲染共用同一个函数，两边算出不一样页大小就会行错位）。
describe('表值图分页档位', () => {
  it('三档原样通过，越界与脏值分别收到上限/回落缺省', () => {
    expect(TABLE_VALUE_PAGE_SIZES).toEqual([20, 50, 100]);
    expect(TABLE_VALUE_PAGE_SIZE_DEFAULT).toBe(20);
    expect(TABLE_VALUE_PAGE_SIZE_MAX).toBe(100);
    for (const n of TABLE_VALUE_PAGE_SIZES) expect(pageSizeOf({ pageSize: n })).toBe(n);
    // 存量配置里可能残留旧的大页（旧 maxRows/pageLimit 时代有人手填过 500）
    expect(pageSizeOf({ pageSize: 5000 })).toBe(100);
    expect(pageSizeOf({ pageSize: 0 })).toBe(20);
    expect(pageSizeOf({ pageSize: -1 })).toBe(20);
    expect(pageSizeOf({ pageSize: 'abc' })).toBe(20);
    expect(pageSizeOf({ pageSize: 33.7 })).toBe(33);
    expect(pageSizeOf({})).toBe(20);
    expect(pageSizeOf(undefined)).toBe(20);
  });

  // 旧三旋钮（是否分页 / 页大小 / 前端行上限）已下线：前端源码里再出现它们，
  // 就是在给用户返一个改了不会改变任何行为的空承诺（ui-vis-library-style §2 同源防线）。
  it('已退役的分页旋钮不得再出现在渲染/配置/取数链路里', () => {
    const retired = ['enableServerPagination', 'pageLimit', 'maxRows'];
    for (const f of ['components/editor/ChartDataSections.tsx', 'components/DashboardChart.tsx', 'stores/dashboardStore.ts']) {
      const src = fs.readFileSync(path.resolve(__dirname, '..', '..', f), 'utf8');
      for (const key of retired) expect(src, `${f} 仍引用已退役旋钮 ${key}`).not.toContain(key);
    }
    // 模板 config 白名单也不能再登记它（否则新模板又能写出一个不生效的键）
    const tpl = fs.readFileSync(path.resolve(__dirname, '..', 'dashboardTemplates.ts'), 'utf8');
    const whitelist = tpl.slice(tpl.indexOf('TEMPLATE_CONFIG_KEYS'), tpl.indexOf('REMOTE_ASSET_TYPES'));
    for (const key of retired) expect(whitelist, `模板白名单仍登记 ${key}`).not.toContain(key);
  });
});

describe('数据页与嵌入增强配置（紧凑筛选栏 / KPI / 徽标 / 隐藏列 / 行过滤）', () => {
  it('filterBar 默认关闭且存量 filters 不变；开启时读 subtitle 并回退 pageHeader.subtitle', () => {
    const defaults = {
      enabled: false, sticky: true, autoApply: false, subtitle: '', showUpdatedAt: true,
      hiddenParams: [], paramOrder: [],
      visible: true, backgroundColor: '', textColor: '', labelColor: '', borderColor: '',
      showBorder: true, borderRadius: 0, paddingX: 16, controlHeight: 32, fontSize: 12, gap: 16,
      align: 'between', wrap: 'wrap', showQueryButton: true, showResetButton: true, queryLabel: '', resetLabel: '',
    };
    expect(filterBarConfigOf(undefined)).toEqual(defaults);
    expect(filterBarConfigOf({ pageHeader: { subtitle: '默认近 90 天' } })).toMatchObject({ enabled: false, subtitle: '默认近 90 天' });
    const fb = filterBarConfigOf({ filterBar: { enabled: true, autoApply: true, sticky: false, subtitle: ' 执行概览 ', showUpdatedAt: false } });
    expect(fb).toEqual({ ...defaults, enabled: true, autoApply: true, sticky: false, subtitle: '执行概览', showUpdatedAt: false });
  });

  it('filterBar 显式空 subtitle 不回退页头副标题；新样式字段净化越界与危险 CSS', () => {
    expect(filterBarConfigOf({ pageHeader: { subtitle: '默认副标题' }, filterBar: { enabled: true, subtitle: '' } }).subtitle).toBe('');
    const fb = filterBarConfigOf({ filterBar: {
      enabled: true, backgroundColor: 'url(javascript:alert(1))', textColor: '#ffffff',
      controlHeight: 999, fontSize: 2, paddingX: -5, align: 'bogus', wrap: 'nowrap',
      showQueryButton: false, queryLabel: '执行',
    } });
    expect(fb.backgroundColor).toBe('');
    expect(fb.textColor).toBe('#ffffff');
    expect(fb.controlHeight).toBe(64);
    expect(fb.fontSize).toBe(10);
    expect(fb.paddingX).toBe(0);
    expect(fb.align).toBe('between');
    expect(fb.wrap).toBe('nowrap');
    expect(fb.showQueryButton).toBe(false);
    expect(fb.queryLabel).toBe('执行');
  });

  it('filterBarCandidateNames 剔除已驱动与重名、按 paramOrder 排序且保留隐藏项', () => {
    expect(filterBarCandidateNames(['b', 'a', 'a', '', ' driven ', 'c'], ['driven'], ['c', 'a']))
      .toEqual(['c', 'a', 'b']);
  });

  it('filterBar hiddenParams/paramOrder 去空去重净化，filterBarParamRows 过滤并稳定排序', () => {
    const fb = filterBarConfigOf({
      filterBar: { enabled: true, hiddenParams: [' region ', '', 'region', 123], paramOrder: [' time_window ', 'time_window', 'region'] },
    });
    expect(fb.hiddenParams).toEqual(['region']);
    expect(fb.paramOrder).toEqual(['time_window', 'region']);

    const rows = [{ param: { name: 'region' } }, { param: { name: 'clinic' } }, { param: { name: 'time_window' } }, { param: { name: 'grain' } }];
    // region 被隐藏 → 不出现；time_window 提到最前；未列入 paramOrder 的 clinic/grain 保持原相对顺序排后
    expect(filterBarParamRows(rows, fb).map(r => r.param.name)).toEqual(['time_window', 'clinic', 'grain']);
    // 空顺序保持原数组顺序，不改入参
    expect(filterBarParamRows(rows, { hiddenParams: [], paramOrder: [] }).map(r => r.param.name))
      .toEqual(['region', 'clinic', 'time_window', 'grain']);
    expect(rows[0].param.name).toBe('region');
  });

  it('kpiConfigOf 拒收脚本/标签注入但允许花括号模板；kpiCardModel 已百分数值不再乘 100', () => {
    expect(kpiConfigOf({ kpi: { valueField: '总量', captionTemplate: '提交率 {value}%' } })).toEqual({
      valueField: '总量', captionTemplate: '提交率 {value}%',
    });
    expect(kpiConfigOf({ kpi: { valueField: 'x', captionTemplate: '<script>alert(1)</script>' } })).toEqual({ valueField: 'x' });
    const model = kpiCardModel([{ 总量: 12345, 环比: -3.25, 提交率: 92.5, 创建: 200 }], {
      valueField: '总量', deltaField: '环比', captionField: '提交率',
      captionTemplate: '提交率 {value}%（创建 {创建}）',
    });
    expect(model).toMatchObject({
      hasValue: true, valueText: '12,345', hasDelta: true, deltaText: '-3.25% vs previous period', deltaUp: false,
      hasCaption: true, captionText: '提交率 92.5%（创建 200）',
    });
    // 0 环比是中性（deltaUp=null），不得染成下跌红；静态 caption 兜底
    const flat = kpiCardModel([{ v: 10, d: 0 }], { valueField: 'v', deltaField: 'd', caption: '占部署设备' }, 'v');
    expect(flat.deltaUp).toBeNull();
    expect(flat.captionText).toBe('占部署设备');
    // 空行不伪造 0 值
    expect(kpiCardModel([], { valueField: 'v' }).hasValue).toBe(false);
  });

  it('徽标颜色取 CSS 变量令牌；isFlagOn 只认真实真值', () => {
    expect(badgeToneStyle('green').color).toBe('hsl(var(--chart-2))');
    expect(badgeToneStyle('unknown').color).toBe('hsl(var(--muted-foreground))');
    expect(badgeToneStyle('amber').background).toContain('hsl(var(--chart-3)');
    expect([1, '1', true, 'true', ' TRUE '].every(isFlagOn)).toBe(true);
    expect([0, '0', false, '', null, 'yes'].some(isFlagOn)).toBe(false);
  });

  it('徽标规则/隐藏列/行过滤白名单与多标记同格并存', () => {
    const cfg = {
      hiddenColumns: ['flag_new', 'flag_idle', 'flag_new'],
      cellBadges: [{ field: 'level', value: 'high', label: 'High', tone: 'red' }],
      badgeFlagColumns: [
        { field: 'flag_new', label: 'New', tone: 'green', targetField: 'clinic_name' },
        { field: 'flag_idle', label: 'No activity', tone: 'amber', targetField: 'clinic_name' },
        { field: '', label: '坏规则' },
      ],
      filters: [{ field: 'flag_idle', op: 'eq', value: 1 }],
    };
    expect(hiddenColumnsOf(cfg)).toEqual(['flag_new', 'flag_idle']);
    expect(visibleTableColumns(['clinic_name', 'flag_new', 'flag_idle'], cfg)).toEqual(['clinic_name']);
    // 全被隐藏时回退全量列，绝不渲 0 列空表
    expect(visibleTableColumns(['flag_new'], { hiddenColumns: ['flag_new'] })).toEqual(['flag_new']);
    expect(cellBadgeRulesOf(cfg)).toHaveLength(1);
    const flags = badgeFlagRulesOf(cfg);
    expect(flags).toHaveLength(2);
    expect(flags.filter(f => (f.targetField || f.field) === 'clinic_name')).toHaveLength(2);
    expect(filterTableRows([{ n: 'A', flag_idle: 1 }, { n: 'B', flag_idle: 0 }], cfg)).toEqual([{ n: 'A', flag_idle: 1 }]);
  });

  it('layout_executive 合法 grid 走 KPI 行 + 多列网格，不误入两栏分支', () => {
    const charts = [
      { id: 1, chart_type: 'big_number_trend', config: {}, position: { x: 0, y: 0, w: 300, h: 100 } },
      { id: 2, chart_type: 'bar', config: {}, position: { x: 0, y: 0, w: 300, h: 200 } },
      { id: 3, chart_type: 'bar', config: {}, position: { x: 0, y: 0, w: 300, h: 200 } },
      { id: 4, chart_type: 'bar', config: {}, position: { x: 0, y: 0, w: 300, h: 200 } },
    ] as any;
    const { positions } = applyBoardLayout(charts, {
      grid: { canvasW: 1440, canvasH: 900, cols: 3, rows: 3, kpiRow: { height: 120, count: 4 } },
    }, { width: 1440, height: 900 });
    // 没有 columns 字段时，普通图按 3 列铺开（x 落在 3 个不同列起点上）
    const restX = [2, 3, 4].map(id => positions[id].x);
    expect(new Set(restX).size).toBe(3);
  });
});
