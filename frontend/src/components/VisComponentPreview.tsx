import { useId } from 'react';
import type { VisComponent } from '@/api/visLibrary';
import { sanitizeStyle, sanitizePack } from '@/lib/dashboardDesign';
import { enterClass, enterStaggerStyle, motionCssVars, sanitizeMotion } from '@/lib/motion';
import { cn } from '@/lib/utils';
import { CHART_TYPES, areaFadeStops } from './DashboardChart';
import { FileText, Map } from 'lucide-react';
import { useTranslation } from 'react-i18next';

const FALLBACK = ['#334155', '#64748b', '#94a3b8'];
const colorsOf = (value: unknown): string[] => {
  const colors = Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string' && !!v) : [];
  return colors.length ? colors : FALLBACK;
};
// 预览文案与条目名同一事实源：曾因两套词表(预览“文本标签” vs 名称“文本展示框”)让用户分不清哪个预览对应哪个控件
const WIDGET_PREVIEW_TEXT: Record<string, string> = Object.fromEntries(
  CHART_TYPES.filter(t => t.category === 'widget').map(t => [t.value, t.label]),
);
const TYPE_LABELS: Record<string, string> = Object.fromEntries(CHART_TYPES.map(t => [t.value, t.label]));
/**
 * 字模适用类型 → 业务名（ui-resource-display.md：不得把 widget_select 这类内部类型名当主要展示）。
 * chart_type 支持逗号分隔多类（一个控件字模盖住输入框+数字框，或整个按钮族）。
 */
export function typeLabelsOf(chartType?: string | null): string {
  const types = (chartType || '').split(',').map(s => s.trim()).filter(Boolean);
  if (!types.length) return '通用（不限类型）';
  return types.map(t => TYPE_LABELS[t] || `${t}（未知类型）`).join(' / ');
}

/** 面积渐隐 defs：色标与 DashboardChart 的 `areaFadeStops` 同一份数学（预览即预期效果基准） */
function AreaFadeDefs({ id, color, stops }: { id: string; color: string; stops: { top: number; bottom: number } }) {
  return <defs>
    <linearGradient id={id} x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stopColor={color} stopOpacity={stops.top} />
      <stop offset="100%" stopColor={color} stopOpacity={stops.bottom} />
    </linearGradient>
  </defs>;
}

// 轻量、不挂 G2 的形状预览: 让 line/pie/radar/gauge/funnel 等不再都显示成柱状图。
export function ShapePreview({ type, palette, cfg }: { type: string; palette: string[]; cfg: any }) {
  const { t } = useTranslation('ui');
  const gid = `areafade-${useId().replace(/[^a-zA-Z0-9_-]/g, '')}`;
  palette = colorsOf(palette);
  const c = (i: number) => palette[i % palette.length];
  // 面积填色与真实渲染同源：预览画平涂、线上画渐隐（或反之）就是"字模预览与渲染不一致"缺陷
  const fade = areaFadeStops(cfg);
  const areaPaint = (i: number) => (fade ? `url(#${gid})` : c(i));
  if (type.startsWith('widget_')) {
    const text = WIDGET_PREVIEW_TEXT[type];
    return <div data-preview-type={type} className="flex h-16 items-center justify-center p-2"><span className="flex h-8 w-full items-center justify-center border px-2 text-[10px]" style={{ background: cfg.backgroundColor, color: cfg.textColor || c(0), borderColor: cfg.borderColor || c(1), borderRadius: cfg.borderRadius ?? 6 }}>{text || '控件'}</span></div>;
  }
  const line = '0,30 18,12 36,22 54,6 72,16 100,9';
  switch (type) {
    case 'line': case 'timeseries_line':
      return <svg viewBox="0 0 100 40" className="h-16 w-full" preserveAspectRatio="none">
        {cfg.areaFill && fade && <AreaFadeDefs id={gid} color={c(0)} stops={fade} />}
        {cfg.areaFill && <polygon points={`0,40 ${line} 100,40`} fill={areaPaint(0)} opacity={fade ? 1 : (cfg.areaOpacity ?? 0.2)} />}
        {cfg.smooth ? <path d="M0 30 C8 30 10 12 18 12 S28 22 36 22 S46 6 54 6 S64 16 72 16 S90 9 100 9" fill="none" stroke={c(0)} strokeWidth={cfg.lineWidth || 2} />
          : <polyline points={line} fill="none" stroke={c(0)} strokeWidth={cfg.lineWidth || 2} strokeLinejoin="round" />}
      </svg>;
    case 'area': case 'timeseries_area':
      return <svg viewBox="0 0 100 40" className="h-16 w-full" preserveAspectRatio="none">
        {fade && <AreaFadeDefs id={gid} color={c(0)} stops={fade} />}
        <polygon points={`0,40 ${line} 100,40`} fill={areaPaint(0)} opacity={fade ? 1 : (cfg.areaOpacity || 0.25)} />
        <polyline points={line} fill="none" stroke={c(0)} strokeWidth={2} />
      </svg>;
    case 'donut':
      return <div data-preview-type="donut" className="mx-auto h-16 w-16 rounded-full" style={{
        background: `conic-gradient(${palette.slice(0, 5).map((p, i, a) => `${p} ${i * (100 / Math.min(a.length, 5))}% ${(i + 1) * (100 / Math.min(a.length, 5))}%`).join(',')})`,
        maskImage: `radial-gradient(circle, transparent ${(Number(cfg.donutInnerRatio ?? 0.698) * 100).toFixed(0)}%, #000 ${(Number(cfg.donutInnerRatio ?? 0.698) * 100 + 1).toFixed(0)}%)`,
        WebkitMaskImage: `radial-gradient(circle, transparent ${(Number(cfg.donutInnerRatio ?? 0.698) * 100).toFixed(0)}%, #000 ${(Number(cfg.donutInnerRatio ?? 0.698) * 100 + 1).toFixed(0)}%)`,
      }} />;
    case 'combo':
      return <svg data-preview-type="combo" viewBox="0 0 100 40" className="h-16 w-full">
        {[16, 26, 20, 30, 24].map((h, i) => <rect key={i} x={6 + i * 19} y={38 - h} width="11" height={h} fill={c(0)} rx={cfg.borderRadius ?? 3} />)}
        <polyline points="11,26 30,18 49,21 68,10 87,14" fill="none" stroke={c(1)} strokeWidth={cfg.lineWidth || 2.5} />
      </svg>;
    case 'progress_rank':
      return <div data-preview-type="progress_rank" className="flex h-16 flex-col justify-center gap-1.5 px-2">
        {[90, 72, 54, 38].map((w, i) => (
          <div key={i} style={{ height: cfg.barHeight || 6, borderRadius: 999, background: cfg.barTrackColor || '#e2e8f0', overflow: 'hidden' }}>
            <div style={{ width: `${w}%`, height: '100%', borderRadius: 999, background: cfg.barFill || c(i) }} />
          </div>
        ))}
      </div>;
    case 'pie':
      return <div className="mx-auto h-16 w-16 rounded-full" style={{
        background: `conic-gradient(${palette.slice(0, 5).map((p, i, a) => `${p} ${i * (100 / Math.min(a.length, 5))}% ${(i + 1) * (100 / Math.min(a.length, 5))}%`).join(',')})`,
        maskImage: `radial-gradient(circle, transparent ${((cfg.innerRadius ?? 0.55) * 100).toFixed(0)}%, #000 ${((cfg.innerRadius ?? 0.55) * 100 + 1).toFixed(0)}%)`,
        WebkitMaskImage: `radial-gradient(circle, transparent ${((cfg.innerRadius ?? 0.55) * 100).toFixed(0)}%, #000 ${((cfg.innerRadius ?? 0.55) * 100 + 1).toFixed(0)}%)`,
      }} />;
    case 'radar':
      return <svg viewBox="0 0 100 40" className="h-16 w-full">
        <polygon points="50,4 88,20 70,36 30,36 12,20" fill={c(0)} opacity={cfg.areaOpacity || 0.25} stroke={c(0)} strokeWidth={1.5} />
        <polygon points="50,12 74,22 62,32 38,32 26,22" fill="none" stroke={c(1)} strokeWidth={1} opacity={0.6} />
      </svg>;
    case 'gauge':
      return <svg viewBox="0 0 100 50" className="h-16 w-full"><path d="M15 42 A35 35 0 0 1 85 42" fill="none" stroke={c(1)} strokeWidth="8" opacity="0.25" /><path d="M15 42 A35 35 0 0 1 74 17" fill="none" stroke={c(0)} strokeWidth="8" /><path d="M50 42 L72 18" stroke={c(0)} strokeWidth="2" /><circle cx="50" cy="42" r="3" fill={c(0)} /></svg>;
    case 'funnel':
      return <div className="flex h-16 flex-col items-center justify-center gap-1">
        {[100, 78, 56, 34].map((w, i) => <span key={i} style={{ width: `${w}%`, height: 12, background: c(i), clipPath: 'polygon(0 0, 100% 0, 85% 100%, 15% 100%)' }} />)}
      </div>;
    case 'scatter': case 'bubble':
      return <svg viewBox="0 0 100 40" className="h-16 w-full">
        {[[15, 28, 3], [35, 14, 4], [52, 24, 2.5], [70, 10, 5], [86, 20, 3.5]].map(([x, y, r], i) =>
          <circle key={i} cx={x} cy={y} r={r} fill={c(i)} opacity={0.85} />)}
      </svg>;
    case 'heatmap': case 'calendar_heatmap':
      return <div className="grid h-16 grid-cols-5 gap-1 p-1">
        {Array.from({ length: 15 }, (_, i) => <span key={i} className="rounded-sm" style={{ background: c(Math.floor(i / 5)), opacity: 0.35 + (i % 5) * 0.15 }} />)}
      </div>;
    case 'word_cloud':
      return <div className="flex h-16 flex-wrap items-center justify-center gap-2 p-1 text-[10px] font-semibold">
        {['数据', '分析', '指标', '趋势', '维度'].map((w, i) => <span key={w} style={{ color: c(i), fontSize: 9 + i * 2 }}>{w}</span>)}
      </div>;
    case 'sankey':
      return <svg viewBox="0 0 100 40" className="h-16 w-full">
        {[0, 1, 2].map(i => <path key={i} d={`M0,${8 + i * 10} C40,${8 + i * 10} 60,${20 - i * 6} 100,${20 - i * 6}`} fill="none" stroke={c(i)} strokeWidth={4} opacity={0.7} />)}
      </svg>;
    case 'tree':
      return <svg viewBox="0 0 100 50" className="h-16 w-full"><path d="M50 8 V24 H15 V40 M50 24 V40 M50 24 H85 V40" fill="none" stroke={c(1)} />{[[50, 8], [15, 40], [50, 40], [85, 40]].map(([x, y], i) => <circle key={i} cx={x} cy={y} r="5" fill={c(i)} />)}</svg>;
    case 'treemap':
      return <svg viewBox="0 0 100 50" className="h-16 w-full">{[[0, 0, 56, 50], [58, 0, 42, 28], [58, 30, 24, 20], [84, 30, 16, 20]].map(([x, y, w, h], i) => <rect key={i} x={x} y={y} width={w} height={h} fill={c(i)} />)}</svg>;
    case 'boxplot':
      return <svg viewBox="0 0 100 50" className="h-16 w-full">{[20, 50, 80].map((x, i) => <g key={x} stroke={c(i)}><path d={`M${x} 4 V46 M${x - 5} 4 H${x + 5} M${x - 5} 46 H${x + 5}`} /><rect x={x - 9} y={13 + i * 2} width="18" height="22" fill={c(i)} fillOpacity="0.3" /><path d={`M${x - 9} 25 H${x + 9}`} /></g>)}</svg>;
    case 'waterfall':
      return <svg viewBox="0 0 100 50" className="h-16 w-full">{[[2, 25, 22], [22, 15, 10], [42, 8, 7], [62, 8, 14], [82, 22, 25]].map(([x, y, h], i) => <g key={i}><rect x={x} y={y} width="15" height={h} fill={c(i)} />{i < 4 && <path d={`M${x + 15} ${y} h5`} stroke={c(1)} strokeDasharray="2 1" />}</g>)}</svg>;
    case 'rose':
      return <svg viewBox="0 0 60 60" className="h-16 w-full">{[24, 18, 28, 16, 22, 26].map((r, i) => <path key={i} d={`M30 30 L30 ${30 - r} A${r} ${r} 0 0 1 ${30 + r * 0.866} ${30 - r * 0.5} Z`} transform={`rotate(${i * 60} 30 30)`} fill={c(i)} stroke="white" strokeWidth="0.5" />)}</svg>;
    case 'radial_bar':
      return <svg viewBox="0 0 60 60" className="h-16 w-full">{[24, 17, 10].map((r, i) => <circle key={r} cx="30" cy="30" r={r} fill="none" stroke={c(i)} strokeWidth="5" strokeDasharray={`${r * (4.8 - i)} ${r * 7}`} transform="rotate(-90 30 30)" />)}</svg>;
    case 'table_value': case 'table':
      return <div className="grid h-16 grid-cols-3 gap-px overflow-hidden rounded border text-center text-[9px]" style={{ color: c(0) }}>{['维度', '指标', '占比', '华东', '128', '48%', '华南', '96', '36%'].map((v, i) => <span key={i} className="border-b p-1" style={{ background: i < 3 ? `${c(0)}18` : undefined }}>{v}</span>)}</div>;
    case 'text_display': case 'big_number_trend':
      return <div className="flex h-16 items-center justify-around text-xs" style={{ color: cfg.valueColor || c(0) }}><div><small>{t("k_ffe630cac3")}</small><strong className="block text-xl">1,234</strong></div>{type === 'big_number_trend' && <svg viewBox="0 0 100 40" className="h-10 w-1/2"><polyline points={line} fill="none" stroke={c(0)} strokeWidth="3" /></svg>}</div>;
    case 'china_map': case 'world_map':
      return <svg viewBox="0 0 100 50" className="h-16 w-full"><path d={type === 'china_map' ? 'M6 15 L18 12 24 5 33 14 42 13 47 18 60 13 71 4 82 8 93 4 90 17 78 22 81 29 69 35 62 43 50 39 42 44 30 37 24 27 12 29 Z' : 'M3 10 L25 4 40 12 32 23 21 20 18 28 8 22 Z M26 27 L42 31 38 44 31 48 Z M48 10 L67 4 95 12 89 23 73 24 65 17 57 23 49 20 Z M51 25 L67 25 64 41 55 43 Z M79 35 L94 33 98 42 83 45 Z'} fill={c(0)} fillOpacity="0.65" stroke={c(1)} /></svg>;
    case 'bar': case 'timeseries_bar':
      return <div className="flex h-16 items-end gap-1 rounded-md p-1">
        {[45, 80, 55, 95, 65].map((h, i) => <span key={i} className="flex-1 rounded-sm" style={{
          height: `${h}%`, background: c(i), borderRadius: cfg.borderRadius ?? 3,
          backgroundImage: cfg.gradient ? `linear-gradient(180deg, ${c(i)}, ${c(i + 1)})` : undefined,
        }} />)}
      </div>;
    case 'bar_race':
      // 竞速条形图示意:横向条形长短错落(逐帧滑动换位)
      return <div className="flex h-16 flex-col justify-center gap-1 p-1">
        {[[92, 0], [70, 1], [48, 2], [30, 3]].map(([w, i]) => (
          <span key={i} style={{ width: `${w}%`, height: 8, background: c(i), borderRadius: cfg.borderRadius ?? 3 }} />
        ))}
      </div>;
    case 'timeline_play':
      // 时序播放示意:生长折线 + 播放按钮
      return <div className="relative h-16 w-full">
        <svg viewBox="0 0 100 40" className="h-16 w-full" preserveAspectRatio="none">
          <polyline points={line} fill="none" stroke={c(0)} strokeWidth={cfg.lineWidth || 2} />
          <circle cx="100" cy="9" r="3" fill={c(0)} />
        </svg>
        <span className="absolute inset-0 flex items-center justify-center">
          <span className="flex h-6 w-6 items-center justify-center rounded-full" style={{ background: c(1) }}>
            <svg viewBox="0 0 10 10" className="h-3 w-3"><polygon points="2,1 9,5 2,9" fill="#fff" /></svg>
          </span>
        </span>
      </div>;
    default:
      return <div className="flex h-16 items-center justify-center text-xs text-muted-foreground">{type || '通用样式'}</div>;
  }
}

export default function VisComponentPreview({ c }: { c: VisComponent }) {
  const { t } = useTranslation('ui');
  const sc = sanitizeStyle(c.style_config), cfg = sc.config || {};
  const palette = colorsOf(sc.palette || cfg.colorScheme);
  if (c.category === 'theme_pack') {
    const pk = sanitizePack(c.style_config);
    const pal = colorsOf(pk.palette);
    return <div className="overflow-hidden rounded-md border p-2" style={{
      backgroundColor: pk.background?.backgroundColor, backgroundImage: pk.background?.backgroundImage, backgroundSize: pk.background?.backgroundSize,
    }}>
      <div className="flex gap-1">{pal.slice(0, 6).map((col: string, i: number) => <span key={i} className="h-1.5 flex-1 rounded-sm" style={{ background: col }} />)}</div>
      <div className="mt-2 grid grid-cols-3 gap-1">{['bar', 'line', 'pie'].map(type => <div key={type} className="overflow-hidden rounded p-1" style={{ background: pk.card?.cardBg, border: pk.card?.cardBorder, borderRadius: pk.card?.cardRadius }}><ShapePreview type={type} palette={pal} cfg={{ ...pk.charts?.default, ...pk.charts?.[type] }} /></div>)}</div>
    </div>;
  }
  if (c.category === 'screen_background') return <div className="h-16 rounded-md border" style={{
    backgroundColor: sc.backgroundColor, backgroundImage: sc.backgroundImage, backgroundSize: sc.backgroundSize,
  }} />;
  if (c.category === 'kpi_card') return <div className="flex h-16 flex-col justify-center rounded-md border px-3" style={{
    background: cfg.cardBg, border: cfg.cardBorder, boxShadow: cfg.glow, borderRadius: cfg.cardRadius ?? cfg.borderRadius,
  }}><span className="text-[10px]" style={{ color: cfg.labelColor }}>{t("k_ffe630cac3")}</span><strong style={{ color: cfg.valueColor }}>1,234</strong></div>;
  if (c.category === 'widget_style') {
    // 控件样式预览与 DashboardChart 控件分支同源：同一批 widgetStyle 键（背景/描边/圆角/内距/字号/高度/行高），
    // 预览与真实渲染不一致就属样式缺陷（ui-vis-library-style.md §2）。
    const ws = sc.widgetStyle || {};
    // 预览框固定高 80px：以前拿 ws.height（32/64）直接画三行，内容一定撑破 h-16 盒子
    // —— 管理页卡片预览压住标题、卡片长短不一。缩到 26px 以内保证预览与真实渲染同配色、同形状。
    const fieldHeight = Math.min(ws.height ?? 24, 26);
    const box: React.CSSProperties = {
      display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
      background: ws.backgroundColor, color: ws.textColor,
      border: ws.borderColor ? `${ws.borderWidth ?? 1}px ${ws.borderStyle || 'solid'} ${ws.borderColor}` : undefined,
      borderRadius: ws.borderRadius, padding: ws.padding ?? '4px 8px',
      fontSize: ws.fontSize ?? 12, height: fieldHeight, lineHeight: ws.lineHeight,
      boxShadow: ws.boxShadow, boxSizing: 'border-box', overflow: 'hidden', whiteSpace: 'nowrap',
    };
    // 真实控件就是「标签 + 输入区」同行（labelPosition=left），预览按同一形状画，labelWidth 旋钮也真实消费
    const row = (text: string, grow: boolean) => <div key={text} className="flex w-full min-w-0 items-center"
      style={{ gap: ws.gap ?? 6 }}>
      <span className="shrink-0 truncate leading-none" style={{
        width: ws.labelWidth ? Math.min(ws.labelWidth, 48) : undefined,
        color: ws.textColor, fontSize: Math.max((ws.fontSize ?? 12) - 1, 9),
      }}>{t("k_ae0a7afece")}</span>
      <span style={{ ...box, flex: grow ? '1 1 auto' : '0 0 58%', minWidth: 0 }}>{text}</span>
    </div>;
    return <div data-preview-type="widget_style"
      className="flex h-20 flex-col justify-center overflow-hidden rounded-md border bg-muted/20 px-2"
      style={{ gap: Math.min(ws.gap ?? 6, 8) }}>
      {row('请输入内容', true)}
      {row('请选择 ▾', false)}
    </div>;
  }
  if (c.category === 'layout_template') return <div className="grid h-16 grid-cols-3 gap-1 rounded-md border bg-muted/20 p-2">
    {Array.from({ length: sc.grid?.columns ? 2 : 6 }, (_, i) => <span key={i} className={`rounded-sm bg-muted-foreground/25 ${sc.grid?.columns && i === 0 ? 'col-span-2' : ''}`} />)}
  </div>;
  if (c.category === 'decoration_frame') return <div className="flex h-16 items-center rounded-md border px-3 text-xs" style={{
    background: cfg.titleBarBg, border: cfg.borderStyle, color: cfg.titleColor,
    borderBottom: cfg.showUnderline ? `2px solid ${cfg.underlineColor}` : undefined,
  }}>{t("k_6c694994c7")}</div>;
  if (c.category === 'report_template') {
    const fmt = (c.style_config as any)?.format || 'markdown';
    return <div className="flex h-16 flex-col items-center justify-center rounded-md border p-2 text-xs text-muted-foreground">
      <FileText className="h-5 w-5 mb-1" />
      <span>{fmt === 'html' ? 'HTML' : 'Markdown'} 报告模板</span>
    </div>;
  }
  if (c.category === 'map_tile') {
    const sc2 = c.style_config as any;
    const provider = sc2?.provider || 'custom';
    const tileUrl = sc2?.tileUrl || '';
    const providerNames: Record<string, string> = { openstreetmap: 'OSM', amap: '高德', tianditu: '天地图', carto: 'CartoDB', custom: '自定义' };
    // 使用北京附近坐标预览（确保有陆地内容）
    const previewUrl = tileUrl.replace('{z}', '5').replace('{x}', '25').replace('{y}', '12').replace('{r}', '').replace('{apiKey}', sc2?.apiKey || '');
    return (
      <div className="relative h-16 overflow-hidden rounded-md border">
        {previewUrl ? (
          <img src={previewUrl} alt={c.name} className="h-full w-full object-cover" onError={(e) => { (e.target as HTMLImageElement).style.display = 'none'; }} />
        ) : null}
        <div className="absolute inset-0 flex flex-col items-center justify-center bg-black/40 p-1 text-[10px] text-white">
          <Map className="h-4 w-4 mb-0.5" />
          <span>{providerNames[provider] || '地图瓦片'}</span>
        </div>
      </div>
    );
  }
  if (c.category === 'color_theme') return <div className="flex h-16 gap-1 rounded border p-2">{palette.map((color, i) => <span key={i} className="flex-1 rounded" style={{ background: color }} />)}</div>;
  // 动效预设：预览跑的就是渲染面同一套 class + CSS 变量（管理页看到的节奏即真实节奏），
  // 图表段另在编辑弹窗里展示下发给引擎的 animate 值，这里不拿 CSS 假装图表引擎。
  if (c.category === 'motion_preset') {
    const spec = sanitizeMotion(c.style_config).spec;
    return <div className="flex h-16 w-full flex-col justify-center gap-1.5 rounded-md border bg-muted/20 px-3">
      <div style={motionCssVars(spec)} className="flex items-end gap-1.5">
        {[0, 1, 2].map(i => <span key={i} className={cn('h-6 w-10 rounded bg-primary/60', enterClass(spec.enter))} style={enterStaggerStyle(i, spec.enter)} />)}
      </div>
      <div className="truncate text-[10px] text-muted-foreground">
        入场 {spec.enter.effect} {spec.enter.durationMs}ms · 切板 {spec.transition.effect === 'none' ? '直接切换' : spec.transition.effect} · 正文 {spec.reveal.effect === 'none' ? '一次性出现' : spec.reveal.effect}
      </div>
    </div>;
  }
  // chart_style / color_theme: 按图表类型绘制对应形状
  return <div data-preview-type={c.chart_type || 'bar'} className="rounded-md border p-1" style={{ background: sc.viewBg }}>
    <ShapePreview type={c.chart_type || 'bar'} palette={palette} cfg={cfg} />
  </div>;
}
