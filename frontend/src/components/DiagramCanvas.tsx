/**
 * DiagramCanvas — 画布类产物的平台渲染面（流程图 / 状态机 / 架构图 / 时序图 / 脑图）。
 *
 * 为什么不用 mermaid 顶替：mermaid 只接管理解"拓扑"，节点尺寸、字号阶梯、编号圆徽、
 * 图例分排这些**排版语汇**它不吃旋钮；而"我们的图不如 Qoder 画布好看"的差距恰恰在这里。
 * 本组件把排版语汇收进字模库（`ui-vis-library-style.md` §1/§2）：
 * 样式一律经 `useChartDesign().diagramStyle()` 解析，spec 里没有任何色值。
 *
 * 三条渲染合同（新增画布消费方必须遵守，不得另起一处裸渲染）：
 * 1. 颜色必须来自 `resolveDiagramColors()` 解析后的**实色**（SVG 表现属性不吃 `var()`，
 *    导出与 iframe 场景也拿不到主文档变量）；
 * 2. 字模库加载失败必须显式提示 + 可重试，不得静默按内置基线画完声称"已按主题"（§4）；
 * 3. 导出所见即所导：SVG 序列化即当前渲染，不另拼一套样式。
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { AlertTriangle, FileCode, Image as ImageIcon, Maximize2, Minimize, X, ZoomIn, ZoomOut } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { toast } from '@/lib/toast';
import { useChartDesign } from '@/hooks/useChartDesign';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { IS_DARK, useEffectiveTheme } from '@/stores/themeStore';
import { autoLegend, parseDiagramSpec, type DiagramSpec } from '@/lib/diagramSpec';
import { layoutDiagram, measureText, type DiagramLayout, type PlacedEdge, type PlacedNode } from '@/lib/diagramLayout';
import { resolveDiagramColors } from '@/lib/diagramTheme';
import { toStandaloneSvg } from '@/lib/svgRaster';

const MIN_SCALE = 0.2;
const MAX_SCALE = 3;
const SCALE_STEP = 0.2;

export interface DiagramCanvasProps {
  /** 已校验的 spec，或原始对象（内部再解析一次兜底，供 ReportDoc 直接喂文档体） */
  spec: DiagramSpec | Record<string, any>;
  /** 挂载的 diagram_style 字模引用（code/id）；不传则纯随主题包 */
  styleRef?: string | number;
  /** 图型档位覆盖（一般由 spec.kind 决定） */
  kind?: string;
}

const num = (v: unknown, fallback: number) => (typeof v === 'number' && Number.isFinite(v) ? v : fallback);

/** 节点形状：pill/rect/diamond 三档，由字模的 stateKinds[kind].shape 决定；
 *  圆角走字模的 nodeRadius（写死一个默认值就是“字模配了圆角却不生效”那类缺陷）。 */
function NodeShape({ node, shape, fill, stroke, strokeWidth, radius }: {
  node: PlacedNode; shape: string; fill: string; stroke: string; strokeWidth: number; radius: number;
}) {
  const { x, y, w, h } = node;
  if (shape === 'diamond') {
    const points = `${x + w / 2},${y} ${x + w},${y + h / 2} ${x + w / 2},${y + h} ${x},${y + h / 2}`;
    return <polygon points={points} fill={fill} stroke={stroke} strokeWidth={strokeWidth} />;
  }
  const rx = shape === 'pill' ? h / 2 : Math.min(radius, h / 2);
  return <rect x={x} y={y} width={w} height={h} rx={rx} ry={rx} fill={fill} stroke={stroke} strokeWidth={strokeWidth} />;
}

/** 导出供离屏渲染核验（`diagram-lab`）：排版质量必须能在真实浏览器里被看到，
 *  而不是只靠断言推断——历史上四轮"还是挤"的反馈都是因为只测数据不测画面。 */
export function DiagramSvg({ spec, colors, tokens }: {
  spec: DiagramSpec; colors: Record<string, any>; tokens: DiagramLayout;
}) {
  const kinds = colors.stateKinds || {};
  const nodePaint = (kind: string) => {
    const k = kinds[kind] || {};
    return {
      fill: k.fill || colors.nodeFill, stroke: k.stroke || colors.nodeStroke,
      text: k.text || colors.nodeTextColor, shape: k.shape || 'rect',
    };
  };
  const arrow = num(colors.arrowSize, 7);
  const badge = num(colors.badgeSize, 16);

  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox={`0 0 ${tokens.width} ${tokens.height}`}
      width={tokens.width} height={tokens.height} role="img"
      aria-label={spec.title || 'diagram'} style={{ display: 'block' }}>
      <defs>
        <marker id="diagram-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth={arrow} markerHeight={arrow} orient="auto-start-reverse">
          <path d="M 0 0 L 10 5 L 0 10 z" fill={colors.edgeColor} />
        </marker>
      </defs>

      {tokens.bands.map((band) => (
        <g key={band.key}>
          {band.w > 0 && (
            <rect x={band.x} y={band.y} width={band.w} height={band.h}
              fill={colors.laneBg} stroke={colors.laneStroke} strokeWidth={1} strokeOpacity={0.55}
              rx={num(colors.laneRadius, num(colors.nodeRadius, 10))} />
          )}
          {band.label && (
            <g>
              {/* 道名前的色条：把“分组”读成设计而不是灰框套灰框（虚线边框 + 裸文本就是旧版廉价感的来源） */}
              <rect x={band.x + 12} y={band.y + 12} width={3} height={num(colors.laneTitleFontSize, 12) + 3} rx={1.5}
                fill={colors.laneTitleColor} />
              <text x={band.x + 22} y={band.y + num(colors.laneTitleFontSize, 12) + 15}
                fill={colors.laneTitleColor} fontSize={num(colors.laneTitleFontSize, 12)} fontWeight={600}>{band.label}</text>
            </g>
          )}
        </g>
      ))}

      {/* 时序图生命线：上一版把它当成 w:0 的 band 下发，而下面只在 w>0 时画矩形，
          于是参与者之间没有任何竖线，消息箭头看起来就像从表头随意射出的斜线。 */}
      {(tokens.lifelines || []).map((l) => (
        <line key={`life-${l.key}`} x1={l.x} y1={l.y1} x2={l.x} y2={l.y2}
          stroke={colors.edgeColor} strokeWidth={1} strokeDasharray="4 5" strokeOpacity={0.5} />
      ))}

      {tokens.edges.map((e: PlacedEdge, i) => (
        <g key={`${e.from}-${e.to}-${i}`}>
          <path d={e.path} fill="none" stroke={colors.edgeColor} strokeWidth={num(colors.edgeWidth, 1.4)}
            strokeDasharray={e.style === 'dashed' ? '6 4' : undefined} markerEnd="url(#diagram-arrow)" />
          {e.label && e.labelPos && (() => {
            // 标签盒宽度走 measureText（与布局避让同一个算法）：旧的 char×0.32/0.64 估算
            // 对 CJK 偏窄，避让算对了、渲染盒子却小了，字会探出底框。
            const lfs = num(colors.edgeLabelFontSize, 11);
            const textW = measureText(e.label, lfs);
            // 有编号时把圆徽嵌进同一枚胶囊（① 开始处理）：两个独立盒子落在同一条短边上必叠
            const withNum = e.num !== undefined;
            const bs = num(colors.badgeSize, 16);
            const lw = textW + 12 + (withNum ? bs + 8 : 0);
            const lh = Math.max(lfs * 1.6, withNum ? bs + 6 : 0);
            const left = e.labelPos.x - lw / 2;
            const cy = e.labelPos.y;
            return (
              <g>
                <rect x={left} y={cy - lh / 2} width={lw} height={lh}
                  rx={withNum ? lh / 2 : 4}
                  fill={colors.edgeLabelBg} stroke={colors.nodeStroke} strokeWidth={0.6} strokeOpacity={0.7} />
                {withNum && (
                  <>
                    <circle cx={left + 6 + bs / 2} cy={cy} r={bs / 2} fill={colors.badgeBg} stroke={colors.nodeStroke} strokeWidth={0.8} />
                    <text x={left + 6 + bs / 2} y={cy + bs * 0.35} textAnchor="middle"
                      fill={colors.badgeColor} fontSize={bs * 0.62} fontWeight={600}>{e.num}</text>
                  </>
                )}
                <text x={withNum ? left + 10 + bs + textW / 2 : e.labelPos.x} y={cy + lfs * 0.35}
                  textAnchor="middle" fill={colors.edgeLabelColor} fontSize={lfs}>{e.label}</text>
              </g>
            );
          })()}
          {!e.label && e.num !== undefined && e.badgePos && (
            <g>
              {/* 双层：外环取画布底色把编号从连线上抬出来，否则圆徽压在线上读不出数字 */}
              <circle cx={e.badgePos.x} cy={e.badgePos.y} r={badge / 2 + 1.5} fill={colors.edgeLabelBg || colors.background} stroke="none" />
              <circle cx={e.badgePos.x} cy={e.badgePos.y} r={badge / 2} fill={colors.badgeBg} stroke={colors.nodeStroke} strokeWidth={0.8} />
              <text x={e.badgePos.x} y={e.badgePos.y + badge * 0.35} textAnchor="middle"
                fill={colors.badgeColor} fontSize={badge * 0.62} fontWeight={600}>{e.num}</text>
            </g>
          )}
        </g>
      ))}

      {tokens.nodes.map((n) => {
        const paint = nodePaint(n.kind);
        const labelY = n.y + n.h / 2 - (n.sub ? num(colors.nodeFontSize, 13) * 0.35 : 0);
        return (
          <g key={n.key} style={colors.nodeShadow ? { filter: `drop-shadow(${colors.nodeShadow})` } : undefined}>
            <NodeShape node={n} shape={paint.shape} fill={paint.fill} stroke={paint.stroke}
              strokeWidth={num(colors.nodeStrokeWidth, 1)} radius={num(colors.nodeRadius, 10)} />
            <text x={n.x + n.w / 2} y={labelY} textAnchor="middle" dominantBaseline="central"
              fill={paint.text} fontSize={num(colors.nodeFontSize, 13)} fontWeight={600}>{n.label}</text>
            {n.sub && (
              <text x={n.x + n.w / 2} y={labelY + num(colors.nodeFontSize, 13) * 1.25} textAnchor="middle" dominantBaseline="central"
                fill={colors.edgeLabelColor} fontSize={num(colors.labelFontSize, 12)}>{n.sub}</text>
            )}
          </g>
        );
      })}
    </svg>
  );
}

/** 图例 + 补充说明：HTML 层（可换行、可选中复制），不塞进 SVG —— SVG 文本不会自动折行。 */
function DiagramFooter({ spec, colors }: { spec: DiagramSpec; colors: Record<string, any> }) {
  const legend = autoLegend(spec);
  const columns = Math.max(1, num(colors.legendColumns, 2));
  return (
    <>
      {legend.length > 0 && (
        <div className="mt-3 grid gap-x-6 gap-y-1.5 text-xs" style={{ gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))` }}>
          {legend.map((item, i) => (
            <div key={`${item.num ?? 'x'}-${i}`} className="flex items-start gap-2">
              {item.num !== undefined && (
                <span className="mt-0.5 inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px]"
                  style={{ background: colors.badgeBg, color: colors.badgeColor }}>{item.num}</span>
              )}
              <span style={{ color: colors.nodeTextColor }}>{item.text}</span>
            </div>
          ))}
        </div>
      )}
      {(spec.notes || []).length > 0 && (
        <div className="mt-3 space-y-1 border-t pt-2 text-xs leading-relaxed" style={{ borderColor: colors.gridColor, color: colors.edgeLabelColor }}>
          {spec.notes!.map((note, i) => <p key={i}>{note}</p>)}
        </div>
      )}
    </>
  );
}

export default function DiagramCanvas({ spec, styleRef, kind }: DiagramCanvasProps) {
  const { t } = useTranslation('chat');
  const { diagramStyle } = useChartDesign();
  const { error: libError, refresh: refreshLib } = useVisLibrary();
  const theme = useEffectiveTheme();
  const isDark = !!IS_DARK[theme];
  const [expanded, setExpanded] = useState(false);
  const svgWrapRef = useRef<HTMLDivElement>(null);
  // 解析一次：非法 spec 走显式错误态（不静默退代码块，也不画半张图）
  const parsed = useMemo(() => parseDiagramSpec({ ...(spec as object), kind: kind || (spec as any).kind }), [spec, kind]);
  const resolved = useMemo(() => diagramStyle({ kind: parsed.spec?.kind, ref: styleRef }), [diagramStyle, parsed.spec?.kind, styleRef]);
  const colors = useMemo(() => resolveDiagramColors(resolved.style), [resolved.style, isDark]);

  // 布局上提到父组件：父要拿图的自然尺寸算“适应窗口”，不能只在子组件里算完就丢。
  const tokens = useMemo(() => (parsed.spec ? layoutDiagram(parsed.spec, {
    nodeFontSize: num(colors.nodeFontSize, 13), nodePadding: num(colors.nodePadding, 12),
    nodeMinWidth: num(colors.nodeMinWidth, 132), nodeMinHeight: num(colors.nodeMinHeight, 52),
    labelFontSize: num(colors.labelFontSize, 12), titleFontSize: num(colors.titleFontSize, 14),
    laneTitleFontSize: num(colors.laneTitleFontSize, 12), lanePadding: num(colors.lanePadding, 16),
    ranksep: num(colors.ranksep, 56), nodesep: num(colors.nodesep, 28),
    edgeCurvature: num(colors.edgeCurvature, 0.5), badgeSize: num(colors.badgeSize, 16),
    edgeLabelFontSize: num(colors.edgeLabelFontSize, 11),
  }) : null), [parsed.spec, colors]);

  /* 缩放与自适应（真机反馈“看不全、全屏也看不全”的根因修复）：
     旧写法把 scale 施加在外层 div 的百分比宽度上，而 SVG 带硬 width/height 属性
     —— 父级宽度约束不了它，所以 +/− 按钮对图形本身完全无效（“存了不生效”同族），
     图又按自然尺寸（常见 1800×1300）铺在 ~1000px 容器里 → 必然溢出被裁。
     现在：布局尺寸参与算 fit，缩放用 transform（SVG 属性保持自然尺寸，导出不缩水），
     外层撑出 scale 后的占位盒 → 滚动区尺寸与所见一致。 */
  const [zoom, setZoom] = useState<number | null>(null);   // null = 跟随“适应窗口”
  const [box, setBox] = useState({ w: 0, h: 0 });
  const drawW = tokens?.width || 0;
  const drawH = tokens?.height || 0;
  /* 首屏默认按**宽度**铺满（不是宽+高同时塞进视口）：流程图/状态机天然很宽很矮，
     contain 会把字压到 27% 完全面目全非（上一版就是这么错的）—— 宁可纵向滚动，
     也不能把文字缩到不可读。“适应全貌”按钮才做 contain，给人主动看全图用。
     下限 0.45：极宽图也不让字碎掉，靠拖拽/滚动看局部。 */
  const fitScale = drawW && box.w > 24
    ? Math.min(1, Math.max(0.45, (box.w - 24) / drawW))
    : 1;
  const containScale = drawW && drawH && box.w > 24 && box.h > 24
    ? Math.max(MIN_SCALE, Math.min((box.w - 24) / drawW, (box.h - 24) / drawH, 1))
    : 1;
  const scale = zoom ?? fitScale;

  useEffect(() => {
    const el = svgWrapRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => setBox({ w: el.clientWidth, h: el.clientHeight }));
    ro.observe(el);
    setBox({ w: el.clientWidth, h: el.clientHeight });
    return () => ro.disconnect();
  }, [expanded, !!tokens]);

  /* 鼠标控制（用户反馈：全屏后无法用鼠标缩放）：
     全屏直接滚轮；卡片内要 Ctrl/⌘+滚轮 —— 与 MermaidBlock 同一口径，
     否则普通滚动会被画布抢走，整页读不下去。必须用原生监听 + passive:false，
     React 的 onWheel 是 passive 的，preventDefault 无效。 */
  useEffect(() => {
    const el = svgWrapRef.current;
    if (!el) return undefined;
    const onWheel = (ev: WheelEvent) => {
      if (!expanded && !(ev.ctrlKey || ev.metaKey)) return undefined;
      ev.preventDefault();
      const factor = Math.exp(-ev.deltaY * 0.0016);
      const rect = el.getBoundingClientRect();
      // 以光标为锚点缩放：先记下光标对应的图内坐标，缩放后把滚动位算回去，
      // 否则每次放大都从左上角起算，想看的地方一直跑出屏外。
      const px = (el.scrollLeft + ev.clientX - rect.left) / scale;
      const py = (el.scrollTop + ev.clientY - rect.top) / scale;
      const next = Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale * factor));
      setZoom(next);
      requestAnimationFrame(() => {
        el.scrollLeft = px * next - (ev.clientX - rect.left);
        el.scrollTop = py * next - (ev.clientY - rect.top);
      });
      return undefined;
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, [expanded, scale]);

  // 拖拽平移（全屏看局部的必需手段）：按在空白处拖动改滚动位，不抢 SVG 内的文本选中
  const drag = useRef<{ on: boolean; x: number; y: number; sl: number; st: number }>({ on: false, x: 0, y: 0, sl: 0, st: 0 });
  const [panning, setPanning] = useState(false);
  const onPointerDown = (ev: React.PointerEvent) => {
    const el = svgWrapRef.current;
    if (!el || scale >= 1 && el.scrollWidth <= el.clientWidth) return;
    drag.current = { on: true, x: ev.clientX, y: ev.clientY, sl: el.scrollLeft, st: el.scrollTop };
    setPanning(true);
    ev.currentTarget.setPointerCapture?.(ev.pointerId);
  };
  const onPointerMove = (ev: React.PointerEvent) => {
    const el = svgWrapRef.current;
    if (!el || !drag.current.on) return;
    el.scrollLeft = drag.current.sl - (ev.clientX - drag.current.x);
    el.scrollTop = drag.current.st - (ev.clientY - drag.current.y);
  };
  const endPan = (ev: React.PointerEvent) => {
    drag.current.on = false;
    setPanning(false);
    (ev.currentTarget as HTMLElement).releasePointerCapture?.(ev.pointerId);
  };

  if (parsed.errors.length) {
    return (
      <div className="my-3 rounded-lg border bg-card p-3 text-sm">
        <div className="font-medium text-destructive">{t('mermaid.failedTitle')}</div>
        <ul className="mt-1 space-y-0.5 text-xs text-muted-foreground">
          {parsed.errors.map((e, i) => <li key={i}>{e}</li>)}
        </ul>
      </div>
    );
  }
  const active = parsed.spec as DiagramSpec;

  const downloadSvg = () => {
    const markup = svgWrapRef.current?.querySelector('svg')?.outerHTML;
    if (!markup) { toast.error(t('mermaid.pngSizeUnknown')); return; }
    const { markup: standalone } = toStandaloneSvg(markup);
    const blob = new Blob([standalone], { type: 'image/svg+xml;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = `${active.title || 'diagram'}.svg`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  };

  /** PNG 导出铺实底：画布背景可能是 transparent，透明 PNG 贴到深色文档上就是白字看不见。 */
  const downloadPng = async () => {
    const svg = svgWrapRef.current?.querySelector('svg');
    const markup = svg?.outerHTML;
    if (!markup || !svg) { toast.error(t('mermaid.pngSizeUnknown')); return; }
    const w = Number(svg.getAttribute('width')) || 800;
    const h = Number(svg.getAttribute('height')) || 600;
    const url = URL.createObjectURL(new Blob([markup], { type: 'image/svg+xml;charset=utf-8' }));
    try {
      const img = await new Promise<HTMLImageElement>((resolve, reject) => {
        const image = new Image();
        image.onload = () => resolve(image);
        image.onerror = () => reject(new Error(t('mermaid.pngSizeUnknown')));
        image.src = url;
      });
      const ratio = 2;
      const canvas = document.createElement('canvas');
      canvas.width = w * ratio;
      canvas.height = h * ratio;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error(t('mermaid.pngExportFailed'));
      ctx.fillStyle = colors.background && colors.background !== 'transparent' ? colors.background : (isDark ? '#0b0f14' : '#ffffff');
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/png'));
      if (!blob) throw new Error(t('mermaid.pngExportFailed'));
      const pngUrl = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = pngUrl;
      anchor.download = `${active.title || 'diagram'}.png`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(pngUrl), 0);
    } catch (e: any) {
      console.error('[DiagramCanvas] PNG 导出失败', e);
      toast.error(t('mermaid.pngExportFailed'), { description: String(e?.message || e) });
    } finally {
      URL.revokeObjectURL(url);
    }
  };

  const toolbar = (
    <div className="flex items-center gap-0.5 rounded-md border bg-card/90 px-1 py-0.5 shadow-sm backdrop-blur-sm">
      <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => setZoom((z) => Math.max(MIN_SCALE, Number(((z ?? fitScale) - SCALE_STEP).toFixed(2))))}
        title={t('mermaid.zoomOut')} aria-label={t('mermaid.zoomOut')}><ZoomOut className="h-3.5 w-3.5" /></Button>
      {/* 百分比本身就是“回到实际大小”入口（点一下 = 100%），不再另摆一个重置图标按钮：
          两个“重置”语义不同（回 100% vs 适应窗口）并排放只会让人猜哪个是哪个。 */}
      <Button variant="ghost" size="sm" className="h-7 min-w-10 px-1 text-[11px] tabular-nums text-muted-foreground"
        onClick={() => setZoom(1)} title={t('diagram.actualSize')}>{Math.round(scale * 100)}%</Button>
      <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => setZoom((z) => Math.min(MAX_SCALE, Number(((z ?? fitScale) + SCALE_STEP).toFixed(2))))}
        title={t('mermaid.zoomIn')} aria-label={t('mermaid.zoomIn')}><ZoomIn className="h-3.5 w-3.5" /></Button>
      {/* 适应全貌 = 把整张图装进视口（contain）；首屏默认只按宽铺满，两者意图不同必须分开。
          拖拽与滚轮缩放在全屏直接可用，卡片内需 Ctrl/⌘（防抢页面滚动，与 mermaid 同口径）。 */}
      <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => setZoom(containScale)}
        title={t('mermaid.resetZoom')} aria-label={t('mermaid.resetZoom')} disabled={!drawW || !drawH}><Minimize className="h-3.5 w-3.5" /></Button>
      <span className="mx-0.5 h-4 border-l" />
      <Button variant="ghost" size="icon" className="h-7 w-7" onClick={downloadSvg}
        title={t('mermaid.downloadSvg')} aria-label={t('mermaid.downloadSvg')}><FileCode className="h-3.5 w-3.5" /></Button>
      <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => void downloadPng()}
        title={t('mermaid.downloadPng')} aria-label={t('mermaid.downloadPng')}><ImageIcon className="h-3.5 w-3.5" /></Button>
      <span className="mx-0.5 h-4 border-l" />
      <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => { setExpanded((v) => !v); setZoom(null); }}
        title={expanded ? t('mermaid.collapse') : t('mermaid.expand')}
        aria-label={expanded ? t('mermaid.collapse') : t('mermaid.expand')}>
        {expanded ? <X className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
      </Button>
    </div>
  );

  /* 画布体：卡片内给有界高度（fit 需要一个可量视口，否则“适应”无从谈起），
     全屏时铺满剩余视口。展开态不再同时渲染卡片内那一份：两份 DOM 会让 ref
     指向不确定（导出可能拿到背后面那张），且白付一次布局与绘制。 */
  const body = (bounded: boolean) => (
    <div ref={svgWrapRef} className="overflow-auto"
      style={{ background: colors.background, padding: 12, cursor: panning ? 'grabbing' : 'grab',
        height: bounded ? 'min(58vh, 520px)' : '100%' }}
      onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={endPan} onPointerCancel={endPan}>
      <div style={{ width: drawW * scale, height: drawH * scale }}>
        <div style={{ transform: `scale(${scale})`, transformOrigin: 'top left', width: drawW, height: drawH }}>
          <DiagramSvg spec={active} colors={colors} tokens={tokens!} />
        </div>
      </div>
    </div>
  );

  return (
    <>
      <div className="my-3 rounded-lg border bg-card overflow-hidden">
        {active.title && (
          <div className="flex items-center justify-between gap-2 border-b bg-muted/50 px-3 py-2">
            <span className="text-sm font-semibold" style={{ color: colors.nodeTextColor }}>{active.title}</span>
            {toolbar}
          </div>
        )}
        <div className="px-3 py-3">
          {/* 字模库没加载 ⇒ 当前是内置基线，必须让人看见（§4）；缺 diagrams 段（source=baseline）
              仍随 CSS 语义令牌换装，属于"配置未覆盖"而非"加载失败"，不重复打扰。 */}
          {libError && (
            <div className="mb-2 flex items-center gap-2 rounded border border-destructive/30 bg-destructive/5 px-2 py-1 text-[11px] text-destructive">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              <span className="flex-1">{t('mermaid.themeDegraded')}</span>
              <Button variant="ghost" size="sm" className="h-6 px-2 text-[11px]" onClick={() => void refreshLib()}>{t('mermaid.themeRetry')}</Button>
            </div>
          )}
          {!active.title && <div className="mb-2 flex justify-end">{toolbar}</div>}
          {!expanded && body(true)}
          <div className="mt-1 text-[11px] text-muted-foreground">{t('mermaid.wheelHint')}</div>
          <DiagramFooter spec={active} colors={colors} />
        </div>
      </div>

      {expanded && createPortal(
        <div className="fixed inset-0 z-[100] flex flex-col bg-background/95 backdrop-blur-sm">
          <div className="flex items-center justify-between gap-2 border-b px-4 py-2">
            <span className="text-sm font-semibold">{active.title || t('mermaid.fullscreenTitle')}</span>
            {toolbar}
          </div>
          <div className="flex-1 min-h-0">{body(false)}</div>
        </div>,
        document.body,
      )}
    </>
  );
}
