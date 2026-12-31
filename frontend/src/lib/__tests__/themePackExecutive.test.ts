import { describe, expect, it } from 'vitest';
import {
  badgePillToneStyle, fontFamilyValue, kpiCardModel, resolveChartDesign, resolveDashboardDesign,
  sanitizePack, sanitizeShell,
} from '../dashboardDesign';
import { hexToHslTriple, shellCssVars, toHslTripleValue } from '../../hooks/useThemePackShell';
import { buildG2Spec, comboSeriesSpec, donutArcPath, CHART_TYPES } from '../../components/DashboardChart';

describe('theme_pack shell 净化与变量映射（通用能力）', () => {
  it('sanitizeShell 保留含分号的 Google Fonts fontUrl、带 alpha 的 HSL 三元组与渐变 vars，拒绝危险值', () => {
    const s = sanitizeShell({
      colors: { sidebar: '#07153a', 'sidebar-border': '0 0% 100% / 0.1', bad: '<script>' },
      vars: { '--font-display': 'Sora, sans-serif', '--bg-hero': 'linear-gradient(135deg, #061b64, #003ac5 55%, #0084df)', '--evil': 'url(http://x)' },
      fontUrl: 'https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&family=Sora:wght@500;600;700&display=swap',
    });
    expect(s.colors?.sidebar).toBe('#07153a');
    expect(s.colors?.['sidebar-border']).toBe('0 0% 100% / 0.1');
    expect(s.colors?.bad).toBeUndefined();
    expect(s.vars?.['--font-display']).toBe('Sora, sans-serif');
    expect(s.vars?.['--bg-hero']).toContain('linear-gradient(135deg');
    expect(s.vars?.['--evil']).toBeUndefined();
    expect(s.fontUrl).toContain('IBM+Plex+Sans:wght@400;500;600');
    expect(sanitizeShell({ fontUrl: 'https://evil.example.com/x.css);background:red' }).fontUrl).toBeUndefined();
  });

  it('hexToHslTriple / shellCssVars 把 hex 转 HSL 三元组并映射为 -- 前缀变量，vars 原样写入', () => {
    expect(hexToHslTriple('#003ac5')).toBe('222.3 100% 38.6%');
    expect(hexToHslTriple('#fff')).toBe('0 0% 100%');
    expect(toHslTripleValue('210 33% 89%')).toBe('210 33% 89%');
    const vars = shellCssVars({ colors: { primary: '#003ac5' }, vars: { '--radius': '0.625rem' } });
    expect(vars['--primary']).toBe('222.3 100% 38.6%');
    expect(vars['--radius']).toBe('0.625rem');
  });

  it('sanitizePack 保留图表对象旋钮与数组 series 定义（不被 safeValue 滤掉）', () => {
    const pack = sanitizePack({
      mode: 'light',
      palette: ['#003ac5'],
      charts: {
        big_number_trend: { valueLineHeight: 36, kpiSubMarginTop: 4, kpiDeltaStyle: 'arrow', cardPadding: 16 },
        combo: { series: [{ key: 'a', name: 'Scans', field: 'cnt', kind: 'bar' }, { key: 'b', name: 'Rate', field: 'rate', kind: 'line', right: true, color: '#158cfb' }] },
        table_value: { columnLabels: { cnt: 'Scans' }, columnDecimals: { rate: 1 }, badgePill: true },
      },
      shell: { vars: { '--radius': '0.625rem' } },
    });
    expect(pack.charts.big_number_trend.kpiDeltaStyle).toBe('arrow');
    expect(pack.charts.big_number_trend.valueLineHeight).toBe(36);
    expect(pack.charts.combo.series).toHaveLength(2);
    expect(pack.charts.combo.series[1]).toMatchObject({ key: 'b', right: true, kind: 'line' });
    expect(pack.charts.table_value.columnLabels).toEqual({ cnt: 'Scans' });
    expect(pack.charts.table_value.columnDecimals).toEqual({ rate: 1 });
    expect(pack.shell.vars['--radius']).toBe('0.625rem');
  });

  it('resolveChartDesign 按图型合并主题包 charts 段，且 pack.card 不覆盖 charts.default 的 cardPadding', () => {
    const packComp: any = {
      id: 1, code: 'tp_demo', category: 'theme_pack', is_active: 1, is_enabled: 1,
      style_config: {
        mode: 'light', palette: ['#003ac5'],
        card: { cardRadius: 14, cardBg: '#ffffff' },
        charts: { default: { cardPadding: '0 20px 20px 20px', axisLabelWeight: 400 }, big_number_trend: { cardPadding: 16 } },
      },
    };
    const screen = resolveDashboardDesign({ design: { themePack: 'tp_demo' } }, [packComp], { theme: 'light' });
    const dKpi = resolveChartDesign({}, screen, [packComp], 'big_number_trend');
    const dCombo = resolveChartDesign({}, screen, [packComp], 'combo');
    expect(dKpi.config.cardPadding).toBe(16);
    expect(dCombo.config.cardPadding).toBe('0 20px 20px 20px');
    expect(dCombo.config.cardRadius).toBe(14);
    expect(dCombo.config.axisLabelWeight).toBe(400);
  });
});

describe('通用渲染辅助函数', () => {
  it('fontFamilyValue 支持 display/sans/mono 语义令牌与字体栈', () => {
    expect(fontFamilyValue('display')).toContain('var(--font-display');
    expect(fontFamilyValue('sans')).toContain('var(--font-sans');
    expect(fontFamilyValue('mono')).toContain('var(--font-mono');
    expect(fontFamilyValue('')).toBeUndefined();
    expect(fontFamilyValue('Sora, sans-serif')).toBe('Sora, sans-serif');
  });

  it('badgePillToneStyle green 使用 --success 而非 chart-2', () => {
    expect(badgePillToneStyle('green').color).toContain('--success');
    expect(badgePillToneStyle('amber').background).toContain('--warning');
  });

  it('kpiCardModel 支持 valueDecimals/deltaDecimals/valueTemplate/deltaValueText 拆分', () => {
    const m = kpiCardModel([{ v: 12345.6, d: -3.456 }], { valueField: 'v', valueDecimals: 0, deltaField: 'd', deltaDecimals: 1, deltaLabel: 'vs last 30 days' });
    expect(m.valueText).toBe('12,346');
    expect(m.deltaValueText).toBe('-3.5%');
    expect(m.deltaLabelText).toBe('vs last 30 days');
    expect(m.deltaUp).toBe(false);
    expect(m.deltaText).toBe('-3.5% vs last 30 days');
  });

  it('comboSeriesSpec：宽表数值列默认成系列、同 x 聚合、按 xDomain 对齐', () => {
    const r = comboSeriesSpec({ xCol: 'day' }, ['day', 'a', 'b'], [
      { day: 'D2', a: 3, b: 1 }, { day: 'D1', a: 5, b: 2 }, { day: 'D2', a: 4, b: 3 },
    ], ['#111', '#222']);
    expect(r.xDomain).toEqual(['D2', 'D1']);
    expect(r.series.map(s => s.name)).toEqual(['a', 'b']);
    expect(r.series[0].data).toEqual([
      { __x: 'D2', __y: 7, __s: 'a' }, { __x: 'D1', __y: 5, __s: 'a' },
    ]);
  });

  it('comboSeriesSpec：seriesField 长表未声明分组不丢、显式 series 的 right 标记保留', () => {
    const r = comboSeriesSpec({
      xCol: 'day', seriesField: 'metric', yCol: 'v', defaultKind: 'line',
      series: [{ key: 'scans', name: 'Scans', kind: 'bar' }],
    }, ['day', 'metric', 'v'], [
      { day: 'D1', metric: 'scans', v: 10 }, { day: 'D1', metric: 'rate', v: 80 },
    ], ['#111', '#222']);
    expect(r.series.map(s => s.key)).toEqual(['scans', 'rate']);
    expect(r.series[0]).toMatchObject({ kind: 'bar', name: 'Scans' });
    expect(r.series[1]).toMatchObject({ kind: 'line', name: 'rate' });
  });

  it('buildG2Spec combo：右轴系列用 independent y scale + position right，xGrid=false 关纵向网格', () => {
    const spec: any = buildG2Spec('combo', ['day', 'cnt', 'rate'], [
      { day: 'D1', cnt: 1200, rate: 95.5 }, { day: 'D2', cnt: 1500, rate: 96.1 },
    ], {
      xCol: 'day', xGrid: false, axisLine: false, axisTick: false,
      series: [
        { key: 'cnt', name: 'Scans', kind: 'bar', color: '#003ac5' },
        { key: 'rate', name: 'Rate %', field: 'rate', kind: 'line', right: true, color: '#3fd2d5' },
      ],
    }, false, 600, 300);
    expect(spec.type).toBe('view');
    expect(spec.scale.color.domain).toEqual(['Scans', 'Rate %']);
    expect(spec.axis.x.grid).toBe(false);
    expect(spec.axis.x.line).toBe(false);
    expect(spec.axis.x.tick).toBe(false);
    const bar = spec.children.find((c: any) => c.type === 'interval');
    const line = spec.children.find((c: any) => c.type === 'line');
    expect(bar).toBeTruthy();
    expect(line.scale.y.independent).toBe(true);
    expect(line.axis.y.position).toBe('right');
  });

  it('donutArcPath 生成闭合环形扇区，满圆也闭合且不退化', () => {
    const d = donutArcPath(88, 88, 86, 60, 0, Math.PI / 2);
    expect(d.startsWith('M')).toBe(true);
    expect(d.endsWith('Z')).toBe(true);
    expect(d.split('A')).toHaveLength(3);
    const full = donutArcPath(88, 88, 86, 60, 0, Math.PI * 2);
    expect(full).toContain('Z');
  });

  it('sanitizePack 表格 map 键与 percentColumns 经 visualConfig 专用净化器保留；comboSeriesSpec 支持 groupCol 回退', () => {
    const p = sanitizePack({
      charts: {
        table_value: {
          columnLabels: { clinic: 'Clinic' }, columnDecimals: { rate: 1 }, columnSuffix: { rate: '%' },
          percentColumns: ['rate'], headerCellPadding: '8px 12px',
        },
      },
    });
    expect(p.charts.table_value.columnLabels).toEqual({ clinic: 'Clinic' });
    expect(p.charts.table_value.columnDecimals).toEqual({ rate: 1 });
    expect(p.charts.table_value.columnSuffix).toEqual({ rate: '%' });
    expect(p.charts.table_value.percentColumns).toEqual(['rate']);
    const c = comboSeriesSpec(
      { xCol: 'm', yCol: 'v', groupCol: 'g' },
      ['m', 'g', 'v'],
      [{ m: 'Jan', g: 'A', v: 1 }, { m: 'Jan', g: 'B', v: 2 }],
      ['#111', '#222'],
    );
    expect(c.series.map(s => s.key)).toEqual(['A', 'B']);
  });

  it('CHART_TYPES 正式注册 combo/donut/progress_rank', () => {
    const values = CHART_TYPES.map(c => c.value);
    expect(values).toEqual(expect.arrayContaining(['combo', 'donut', 'progress_rank']));
  });
});
