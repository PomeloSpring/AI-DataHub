import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import mermaid from 'mermaid';
import { AlertTriangle, Download, FileCode, Image as ImageIcon, Loader2, Maximize2, Minimize2, RotateCcw, ZoomIn, ZoomOut } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { toast } from '@/lib/toast';
import { hasForeignObject, SvgRasterUnsupportedError, toStandaloneSvg } from '@/lib/svgRaster';
import { useChartDesign } from '@/hooks/useChartDesign';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import {
  applyMermaidTheme, detectMermaidKind, mermaidThemeVariables, resolveDiagramColors,
} from '@/lib/diagramTheme';

// 初始化 mermaid 配置
mermaid.initialize({
  startOnLoad: false,
  theme: 'default',
  securityLevel: 'loose',
  fontFamily: 'inherit',
  // 必须 true：默认 false 时语法错误会让 mermaid 画一张「Syntax error in text / mermaid version x」
  // 的错误 SVG 挂到 document.body，而且**失败路径不清理临时容器**——每次渲染一个新 id，
  // 残留越堆越多，页面左下角就出现一串英文报错。置 true 后失败直接抛错，
  // 由下面的 catch 显式渲染失败态 + 控制台留原文。
  suppressErrorRendering: true,
});

/**
 * 清掉 mermaid 渲染时留在 `document.body` 的临时容器。
 *
 * mermaid v12 的 render 会在 body 下建 `div#d{id}`（sandbox 时还有 `iframe#i{id}`、根 `svg#{id}`），
 * 成功时末尾统一 removeTempElements() 清掉，但**失败路径不清理**；异常若发生在它自己的 try 之外
 * （取不到容器首子节点、模块加载失败等），残留就永久留在页面上。id 由我们生成（`mermaid-xxx`），
 * 所以只删确定归属本次渲染的三个元素，不做前缀清扫，避免误删并发渲染中的其它图。
 */
const removeMermaidTempElements = (id: string) => {
  for (const target of [id, `d${id}`, `i${id}`]) {
    // 用 querySelectorAll 而不是 getElementById：重试时 mermaid 会再建一个同 id 容器，
    // getElementById 只返回第一个，剩下的会永久留在页面上。id 由我们生成，字符集安全无需转义。
    document.querySelectorAll(`[id="${target}"]`).forEach((el) => el.remove());
  }
};

/** 上一版残留的错误 SVG 在模块加载时清一次：同前缀 `dmermaid-` 只可能是我们渲染留下的。 */
const sweepStaleMermaidTempElements = () => {
  if (typeof document === 'undefined') return;
  document.querySelectorAll('div[id^="dmermaid-"]').forEach((el) => el.remove());
};
sweepStaleMermaidTempElements();

/**
 * 模块加载失败：mermaid 的图类型是**按需动态 import** 的（`sequenceDiagram-xxxx.js` 这类 chunk），
 * 网络/CDN 抖一下整张图就废了。mermaid 加载失败**不会**摘掉 detector（只有 registerExternalDiagrams
 * 那条路径才删），所以再调一次 render 会重新发起 import。
 */
const MODULE_LOAD_ERROR = /dynamically imported module|Importing a module script failed|ChunkLoadError|Loading chunk \d+ failed/i;
/** 语法错误：mermaid 的 parse 报错固定以 `Parse error on line N:` 开头。 */
const SYNTAX_ERROR = /^Parse error on line \d+/i;
const RETRY_DELAY_MS = 600;

/**
 * 模块加载失败时重试一次，其余错误直接抛。
 *
 * 只重试一次、且只针对加载失败：语法错误重试没意义；发版时旧 chunk 被清掉（永久 404）重试也救不回来，
 * 那就照实报错让人刷新页面——不能靠重试把真故障糊成「看起来能用」。
 */
async function renderWithRetry(id: string, code: string): Promise<string> {
  try {
    const { svg } = await mermaid.render(id, code);
    return svg;
  } catch (e: any) {
    if (!MODULE_LOAD_ERROR.test(String(e?.message || e))) throw e;
    console.warn('[MermaidBlock] 流程图模块加载失败，重试一次', e);
    await new Promise((resolve) => setTimeout(resolve, RETRY_DELAY_MS));
    const { svg } = await mermaid.render(id, code);
    return svg;
  }
}

interface Props {
  code: string;
  title?: string;
}

const MIN_SCALE = 0.1;
const MAX_SCALE = 3;
const SCALE_STEP = 0.2;
/** 滚轮一格的步长：比按钮细，连续滚动时手感更顺。 */
const WHEEL_STEP = 0.1;
/** 默认自适应：图高不超过视口高度的 65%（上下还要留给消息气泡与输入框），且不小于 240px。 */
const FIT_VIEWPORT_RATIO = 0.65;
const FIT_MIN_HEIGHT = 240;
/** 内容区左右内边距（px-3 × 2），算图宽时必须扣掉。 */
const HOST_PADDING_X = 24;
const PNG_PIXEL_RATIO = 2;

const svgRootTag = (markup: string): string => markup.match(/<svg\b[^>]*>/i)?.[0] ?? '';

const svgRootAttr = (root: string, name: string): string => {
  const hit = root.match(new RegExp(`\\b${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)')`, 'i'));
  return (hit?.[1] ?? hit?.[2] ?? '').trim();
};

/**
 * 取 SVG 的**固有像素尺寸**：优先 `viewBox`，其次绝对 `width`/`height`。
 *
 * 为什么必须自己算：mermaid v12 产出的根标签是 `width="100%"` + `style="max-width:…"`
 * + `viewBox`（无 height），作为图片载入时 `naturalWidth` 为 0。旧实现直接拿 `img.width`
 * 当画布尺寸 → 0×0 画布 → `toBlob` 回 `null` → **点了完全没反应且无任何提示**。
 * 百分比不是固有尺寸，遇到就当没有。
 */
export function resolveSvgSize(markup: string): { width: number; height: number } | null {
  const root = svgRootTag(markup);
  if (!root) return null;

  const viewBox = svgRootAttr(root, 'viewBox').split(/[\s,]+/).map(Number);
  if (viewBox.length === 4 && viewBox[2] > 0 && viewBox[3] > 0) {
    return { width: viewBox[2], height: viewBox[3] };
  }

  const absolute = (raw: string): number | null => {
    if (!raw || raw.includes('%')) return null;
    const value = Number.parseFloat(raw);
    return Number.isFinite(value) && value > 0 ? value : null;
  };
  const width = absolute(svgRootAttr(root, 'width'));
  const height = absolute(svgRootAttr(root, 'height'));
  return width && height ? { width, height } : null;
}

/** 给根标签写上绝对宽高并去掉 `max-width`，让 SVG 作为图片载入时有确定尺寸。 */
export function withIntrinsicSize(markup: string, width: number, height: number): string {
  return markup.replace(/<svg\b([^>]*)>/i, (_match, attrs: string) => {
    const cleaned = attrs
      .replace(/\s(?:width|height)\s*=\s*(?:"[^"]*"|'[^']*')/gi, '')
      .replace(/max-width\s*:\s*[^;"]+;?/gi, '');
    return `<svg${cleaned} width="${Math.round(width)}" height="${Math.round(height)}">`;
  });
}

export interface FitScaleInput {
  viewBoxWidth: number;
  viewBoxHeight: number;
  /** 图宿主可用宽度（已扣掉内容区内边距） */
  containerWidth: number;
  viewportHeight: number;
}

/**
 * 默认缩放 = 让整张图**一屏看全貌**。
 *
 * 图宿主按宽度百分比缩放、高度随 viewBox 比例走，所以「图高 ≤ 可用高度」等价于
 * `containerWidth * (h / w) * scale ≤ availableHeight`。宽图（横向流程图）算出的 scale > 1，
 * 一律夹到 1——默认不放大超过容器宽度，细节交给「放大」与「全屏」。
 * 量不到尺寸（无 viewBox / 容器尚未布局）时返回 1，不猜。
 */
export function computeFitScale({ viewBoxWidth, viewBoxHeight, containerWidth, viewportHeight }: FitScaleInput): number {
  if (!(viewBoxWidth > 0) || !(viewBoxHeight > 0) || !(containerWidth > 0)) return 1;
  const available = Math.max(FIT_MIN_HEIGHT, Math.round(viewportHeight * FIT_VIEWPORT_RATIO));
  const renderedHeight = containerWidth * (viewBoxHeight / viewBoxWidth);
  return Math.min(1, Math.max(MIN_SCALE, Number((available / renderedHeight).toFixed(2))));
}

const TRANSPARENT_BG = /^(transparent|rgba\(0,\s*0,\s*0,\s*0\))$/i;

/** 只认能判定为不透明的颜色：`rgb()` 无 alpha 视为不透明；其余形态（hex/命名色/color()）无法判定 → 继续往上找。 */
const alphaOf = (color: string): number | null => {
  const hit = /^rgba?\(([^)]*)\)$/i.exec(color.trim());
  if (!hit) return null;
  const parts = hit[1].split(/[\s,/]+/).filter(Boolean);
  if (parts.length < 4) return 1;
  const alpha = Number(parts[3]);
  return Number.isFinite(alpha) ? alpha : 1;
};

/**
 * 导出 PNG 必须有**实底**：画布只 `drawImage` 不铺底时产出的是透明 PNG，
 * 白字与半透明标签底框贴到深色背景（PPT/飞书/深色文档）上直接看不见。
 *
 * 口径 = 所见即所导：从图自身往祖先链取**第一个不透明**背景色（半透明不算，
 * 否则导出的仍是透底图）；一路找不到就铺白，绝不产出透明图。
 */
export function resolveExportBackground(el: Element | null): string {
  let node: Element | null = el;
  while (node) {
    const bg = (getComputedStyle(node).backgroundColor || '').trim();
    if (bg && !TRANSPARENT_BG.test(bg)) {
      const alpha = alphaOf(bg);
      if (alpha !== null && alpha >= 1) return bg;
    }
    node = node.parentElement;
  }
  return '#ffffff';
}

const loadImage = (url: string): Promise<HTMLImageElement> =>
  new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('SVG 载入失败，无法绘制到画布'));
    img.src = url;
  });

/** 挂到 DOM 再点：部分浏览器对未挂载的 anchor 不触发下载；revoke 延后一拍免得下载被中断。 */
const saveBlob = (blob: Blob, filename: string) => {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
};

/**
 * 图形宿主：缩放走**宽度百分比**而不是 `transform: scale()`。
 *
 * 为什么：transform 不参与布局——放大后右侧被容器裁掉、缩小后下方留一大片空白，
 * 大流程图（状态机/多对象流程）根本没法看全貌。按宽度缩放后：放大可横向滚动，
 * 缩小真变小并居中。mermaid 产出的 svg 自带 `style="max-width:…"` 内联样式，
 * 必须用 `!` 覆盖才生效。
 */
function DiagramHost({ svg, scale }: { svg: string; scale: number }) {
  return (
    <div
      className="mx-auto [&_svg]:!h-auto [&_svg]:!max-w-none [&_svg]:!w-full"
      style={{ width: `${Math.round(scale * 100)}%` }}
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
}

export default function MermaidBlock({ code, title }: Props) {
  const { t } = useTranslation('chat');
  const [svg, setSvg] = useState('');
  const [error, setError] = useState('');
  const [fitScale, setFitScale] = useState(1);
  const [manualScale, setManualScale] = useState(1);
  const [autoFit, setAutoFit] = useState(true);
  const scale = autoFit ? fitScale : manualScale;
  const [loading, setLoading] = useState(true);
  const [expanded, setExpanded] = useState(false);
  const [downloading, setDownloading] = useState<'png' | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const fullRef = useRef<HTMLDivElement>(null);

  /**
   * 主题同源：图形令牌取自字模库（经 useChartDesign.diagramStyle，与自绘画布同一入口），
   * 以 **front matter 按图注入**而不是改全局 `mermaid.initialize` —— 后者会让一条回答里
   * 多个图并发渲染时互相覆盖配置（initialize 是全局态）。
   *
   * `injected=false` 时不静默：卡片顶部给一行可诊断提示（原因见 applyMermaidTheme 三条规则）。
   */
  const { diagramStyle } = useChartDesign();
  const { error: libError, refresh: refreshLib } = useVisLibrary();
  const themed = useMemo(() => {
    const kind = detectMermaidKind(code);
    const { style } = diagramStyle({ kind });
    // mermaid 把颜色写进 SVG 表现属性，`var()` 在表现属性里不生效 ⇒ 必须先解析成实色
    const applied = applyMermaidTheme(code, mermaidThemeVariables(resolveDiagramColors(style)));
    return { ...applied, kind };
  }, [code, diagramStyle]);

  /** 失败原因只给**可操作的中文分类**：原文（英文 + 内部资源 URL）留给控制台。 */
  const describeRenderError = (e: any): string => {
    const message = String(e?.message || e || '');
    if (MODULE_LOAD_ERROR.test(message)) return t('mermaid.renderFailedLoad');
    if (SYNTAX_ERROR.test(message)) return t('mermaid.renderFailedSyntax');
    return t('mermaid.renderFailed');
  };

  useEffect(() => {
    let mounted = true;
    setLoading(true);
    setError('');

    const render = async () => {
      // 每次渲染独立 id：mermaid 按 id 建/清临时容器，撞 id 会互相删掉对方的
      const id = `mermaid-${Math.random().toString(36).slice(2, 9)}`;
      try {
        const renderedSvg = await renderWithRetry(id, themed.code);
        if (mounted) {
          setSvg(renderedSvg);
          setLoading(false);
        }
      } catch (e: any) {
        // 原始报错只进控制台，页面不甩英文堆栈与内部资源地址
        console.error('[MermaidBlock] 渲染失败', e);
        if (mounted) {
          setError(describeRenderError(e));
          setLoading(false);
        }
      } finally {
        removeMermaidTempElements(id);
      }
    };

    render();
    return () => { mounted = false; };
  }, [themed.code]);

  // 全屏态：ESC 收起 + 锁住页面滚动（否则全屏层下面还能滚，回答会跟着跑）
  useEffect(() => {
    if (!expanded) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setExpanded(false);
    };
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('keydown', onKey);
      document.body.style.overflow = prevOverflow;
    };
  }, [expanded]);

  // 默认自适应：图比一屏高就缩到「看得到全貌」，细节交给放大 / 全屏；
  // 容器尺寸或视口变化（侧栏开合、窗口缩放、全屏切换）时重算。
  useEffect(() => {
    const measure = () => {
      const size = resolveSvgSize(svg);
      const box = expanded ? fullRef.current : cardRef.current;
      setFitScale(computeFitScale({
        viewBoxWidth: size?.width ?? 0,
        viewBoxHeight: size?.height ?? 0,
        containerWidth: (box?.clientWidth ?? 0) - HOST_PADDING_X,
        viewportHeight: window.innerHeight,
      }));
    };
    measure();
    window.addEventListener('resize', measure);
    const box = expanded ? fullRef.current : cardRef.current;
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    if (observer && box) observer.observe(box);
    return () => {
      window.removeEventListener('resize', measure);
      observer?.disconnect();
    };
  }, [svg, expanded]);

  /** 手动缩放以「当前生效的 scale」为基数：从自适应值接着加减，只有「还原」才回到自适应。 */
  const stepZoom = (delta: number) => {
    const base = autoFit ? fitScale : manualScale;
    setAutoFit(false);
    setManualScale(Math.min(MAX_SCALE, Math.max(MIN_SCALE, Number((base + delta).toFixed(2)))));
  };
  const zoomIn = () => stepZoom(SCALE_STEP);
  const zoomOut = () => stepZoom(-SCALE_STEP);
  const resetZoom = () => setAutoFit(true);

  /**
   * 鼠标滚轮缩放：全屏层直接滚；卡片内必须按住 Ctrl / ⌘ 才缩放。
   *
   * 卡片内不直接吃滚轮：Chat 是长会话滚动容器，图上随手一滚就把页面滚动劫持掉，
   * 翻历史会被卡在图上。Ctrl+滚轮本来是浏览器缩放页面的手势，这里接管它——
   * 所以必须 `addEventListener(..., { passive: false })`：React 的 onWheel 是 passive 的，
   * 在里面 preventDefault 不生效（浏览器照样放大页面）。
   */
  useEffect(() => {
    const box = expanded ? fullRef.current : cardRef.current;
    if (!box) return;
    const onWheel = (event: WheelEvent) => {
      if (!event.deltaY) return;
      if (!expanded && !event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const base = autoFit ? fitScale : manualScale;
      const next = base + (event.deltaY < 0 ? WHEEL_STEP : -WHEEL_STEP);
      setAutoFit(false);
      setManualScale(Math.min(MAX_SCALE, Math.max(MIN_SCALE, Number(next.toFixed(2)))));
    };
    box.addEventListener('wheel', onWheel, { passive: false });
    return () => box.removeEventListener('wheel', onWheel);
  }, [expanded, autoFit, fitScale, manualScale]);

  const exportPng = async () => {
    const size = resolveSvgSize(svg);
    if (!size) throw new Error(t('mermaid.pngSizeUnknown'));

    // mermaid 默认产出的 SVG 带 <foreignObject>（HTML 标签），直接画到画布会把画布弄脏，
    // toBlob 必抛 SecurityError（Tainted canvases may not be exported）。先换成等价 SVG 文本；
    // 换不动（公式/嵌入图片/量不到尺寸）由 svgRaster 显式抛错，不出缺标签的图。
    const { markup } = toStandaloneSvg(withIntrinsicSize(svg, size.width, size.height));
    if (hasForeignObject(markup)) throw new Error(t('mermaid.pngForeignObjectLeft'));

    const url = URL.createObjectURL(new Blob([markup], { type: 'image/svg+xml;charset=utf-8' }));
    try {
      const img = await loadImage(url);
      const canvas = document.createElement('canvas');
      canvas.width = Math.round(size.width * PNG_PIXEL_RATIO);
      canvas.height = Math.round(size.height * PNG_PIXEL_RATIO);
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('当前环境不支持 2D 画布，无法导出图片');
      ctx.scale(PNG_PIXEL_RATIO, PNG_PIXEL_RATIO);
      // 先铺实底再画图：透明 PNG 贴到深色背景上会看不清（见 resolveExportBackground）
      ctx.fillStyle = resolveExportBackground(rootRef.current?.querySelector('svg') ?? rootRef.current);
      ctx.fillRect(0, 0, size.width, size.height);
      ctx.drawImage(img, 0, 0, size.width, size.height);

      const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/png'));
      if (!blob) throw new Error(t('mermaid.pngExportFailed'));
      saveBlob(blob, `${title || 'diagram'}.png`);
    } finally {
      URL.revokeObjectURL(url);
    }
  };

  /** 失败原因要能落到具体成因上：浏览器 SecurityError 与「换不动标签」是两种问题。 */
  const describeExportError = (e: any): string => {
    if (e instanceof SvgRasterUnsupportedError) {
      if (e.reason === 'formula') return t('mermaid.pngUnsupportedFormula');
      if (e.reason === 'embedded-image') return t('mermaid.pngUnsupportedImage');
      return t('mermaid.pngUnmeasurable');
    }
    if (e?.name === 'SecurityError') return t('mermaid.pngTainted');
    return String(e?.message || e);
  };

  /** 下载必须**有反馈有结局**：生成中转圈、失败弹原因，不允许静默无反应。 */
  const handleDownload = async (format: 'svg' | 'png') => {
    if (!svg || downloading) return;
    if (format === 'svg') {
      saveBlob(new Blob([svg], { type: 'image/svg+xml;charset=utf-8' }), `${title || 'diagram'}.svg`);
      return;
    }
    setDownloading('png');
    try {
      await exportPng();
    } catch (e: any) {
      console.error('[MermaidBlock] PNG 导出失败', e);
      toast.error(t('mermaid.pngExportFailed'), { description: describeExportError(e) });
    } finally {
      setDownloading(null);
    }
  };

  return (
    <div ref={rootRef} className="my-3 rounded-lg border bg-card overflow-hidden relative">
      {title && (
        <div className="px-3 py-2 border-b bg-muted/50 pr-44">
          <span className="text-sm font-semibold">{title}</span>
        </div>
      )}

      {/* 右上角常驻工具条：原先只有带标题的图才有缩放，无标题的大流程图既不能缩也看不全 */}
      <div className="absolute right-2 top-2 z-10 flex items-center gap-0.5 rounded-md border bg-card/90 px-1 py-0.5 shadow-sm backdrop-blur-sm">
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={zoomOut}
          title={`${t('mermaid.zoomOut')} · ${t('mermaid.wheelHint')}`} aria-label={t('mermaid.zoomOut')}>
          <ZoomOut className="h-3.5 w-3.5" />
        </Button>
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={zoomIn}
          title={`${t('mermaid.zoomIn')} · ${t('mermaid.wheelHint')}`} aria-label={t('mermaid.zoomIn')}>
          <ZoomIn className="h-3.5 w-3.5" />
        </Button>
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={resetZoom}
          title={t('mermaid.resetZoom')} aria-label={t('mermaid.resetZoom')}>
          <RotateCcw className="h-3.5 w-3.5" />
        </Button>
        <span className="mx-0.5 h-4 border-l" />
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => setExpanded(true)}
          title={t('mermaid.expand')} aria-label={t('mermaid.expand')}>
          <Maximize2 className="h-3.5 w-3.5" />
        </Button>
        <span className="mx-0.5 h-4 border-l" />
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => handleDownload('svg')}
          title={t('mermaid.downloadSvg')} aria-label={t('mermaid.downloadSvg')}>
          <FileCode className="h-3.5 w-3.5" />
        </Button>
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => handleDownload('png')}
          disabled={!svg || downloading === 'png'}
          title={downloading === 'png' ? t('mermaid.pngGenerating') : t('mermaid.downloadPng')}
          aria-label={downloading === 'png' ? t('mermaid.pngGenerating') : t('mermaid.downloadPng')}>
          {downloading === 'png'
            ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
            : <ImageIcon className="h-3.5 w-3.5" />}
        </Button>
      </div>

      {/* 无标题时工具条直接浮在图上，会压住流程图右上角——把内容区顶部让出来 */}
      <div ref={cardRef} className={`overflow-auto px-3 pb-3 ${title ? 'pt-3' : 'pt-11'}`} style={{ minHeight: 100 }}>
        {/* 主题未按上时必须**看得见**（ui-vis-library-style §4）：静默按默认主题画完再声称
            “已统一风格”是假成功。字模库加载失败给重试入口；图自带配置只说明原因不代做主。 */}
        {libError && (
          <div className="mb-2 flex items-center gap-2 rounded border border-destructive/30 bg-destructive/5 px-2 py-1 text-[11px] text-destructive">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
            <span className="flex-1">{t('mermaid.themeDegraded')}</span>
            <Button variant="ghost" size="sm" className="h-6 px-2 text-[11px]" onClick={() => void refreshLib()}>
              {t('mermaid.themeRetry')}
            </Button>
          </div>
        )}
        {!libError && !themed.injected && (
          <div className="mb-2 flex items-center gap-2 rounded bg-muted/50 px-2 py-1 text-[11px] text-muted-foreground">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
            <span className="flex-1">{t('mermaid.themeSkipped')}</span>
          </div>
        )}
        {loading ? (
          <div className="flex items-center justify-center h-32 text-muted-foreground text-sm">{t('mermaid.rendering')}</div>
        ) : error ? (
          <div className="p-3 bg-destructive/10 text-destructive text-sm rounded">
            <div className="font-medium mb-1">{t('mermaid.failedTitle')}</div>
            <div className="text-xs">{error}</div>
            <div className="mt-1 text-[11px] text-muted-foreground">{t('mermaid.consoleHint')}</div>
          </div>
        ) : (
          <DiagramHost svg={svg} scale={scale} />
        )}
      </div>

      {/* 全屏查看：与卡片内共用同一份 svg 与 scale，ESC / 收起按钮退出 */}
      {expanded && svg && createPortal(
        <div className="fixed inset-0 z-[100] flex flex-col bg-background/95 backdrop-blur-sm">
          <div className="flex items-center justify-between gap-2 border-b px-4 py-2">
            <span className="text-sm font-semibold">{title || t('mermaid.fullscreenTitle')}</span>
            <div className="flex items-center gap-1">
              <Button variant="ghost" size="icon" className="h-8 w-8" onClick={zoomOut}
                title={t('mermaid.zoomOut')} aria-label={t('mermaid.zoomOut')}>
                <ZoomOut className="h-4 w-4" />
              </Button>
              <Button variant="ghost" size="icon" className="h-8 w-8" onClick={zoomIn}
                title={t('mermaid.zoomIn')} aria-label={t('mermaid.zoomIn')}>
                <ZoomIn className="h-4 w-4" />
              </Button>
              <Button variant="ghost" size="icon" className="h-8 w-8" onClick={resetZoom}
                title={t('mermaid.resetZoom')} aria-label={t('mermaid.resetZoom')}>
                <RotateCcw className="h-4 w-4" />
              </Button>
              <Button variant="ghost" size="icon" className="h-8 w-8" onClick={() => handleDownload('svg')}
                title={t('mermaid.downloadSvg')} aria-label={t('mermaid.downloadSvg')}>
                <Download className="h-4 w-4" />
              </Button>
              <Button variant="ghost" size="icon" className="h-8 w-8" onClick={() => handleDownload('png')}
                disabled={downloading === 'png'}
                title={downloading === 'png' ? t('mermaid.pngGenerating') : t('mermaid.downloadPng')}
                aria-label={downloading === 'png' ? t('mermaid.pngGenerating') : t('mermaid.downloadPng')}>
                {downloading === 'png'
                  ? <Loader2 className="h-4 w-4 animate-spin" />
                  : <ImageIcon className="h-4 w-4" />}
              </Button>
              <Button variant="ghost" size="sm" className="h-8 text-xs" onClick={() => setExpanded(false)}
                title={t('mermaid.collapse')} aria-label={t('mermaid.collapse')}>
                <Minimize2 className="h-4 w-4 mr-1" />{t('mermaid.collapse')}
              </Button>
            </div>
          </div>
          <div ref={fullRef} className="flex-1 overflow-auto p-4">
            <DiagramHost svg={svg} scale={scale} />
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
}
