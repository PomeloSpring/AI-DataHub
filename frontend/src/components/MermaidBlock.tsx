import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import mermaid from 'mermaid';
import { Download, FileCode, Image as ImageIcon, Loader2, Maximize2, Minimize2, RotateCcw, ZoomIn, ZoomOut } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import i18n from '@/i18n';
import { toast } from '@/lib/toast';
import { hasForeignObject, SvgRasterUnsupportedError, toStandaloneSvg } from '@/lib/svgRaster';

// 初始化 mermaid 配置
mermaid.initialize({
  startOnLoad: false,
  theme: 'default',
  securityLevel: 'loose',
  fontFamily: 'inherit',
});

interface Props {
  code: string;
  title?: string;
}

const MIN_SCALE = 0.2;
const MAX_SCALE = 3;
const SCALE_STEP = 0.2;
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
  const [scale, setScale] = useState(1);
  const [loading, setLoading] = useState(true);
  const [expanded, setExpanded] = useState(false);
  const [downloading, setDownloading] = useState<'png' | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let mounted = true;
    setLoading(true);
    setError('');

    const render = async () => {
      try {
        const id = `mermaid-${Math.random().toString(36).slice(2, 9)}`;
        const { svg: renderedSvg } = await mermaid.render(id, code);
        if (mounted) {
          setSvg(renderedSvg);
          setLoading(false);
        }
      } catch (e: any) {
        if (mounted) {
          setError(e?.message || i18n.t('chat:mermaid.renderFailed'));
          setLoading(false);
        }
      }
    };

    render();
    return () => { mounted = false; };
  }, [code]);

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

  const zoomIn = () => setScale((s) => Math.min(Number((s + SCALE_STEP).toFixed(2)), MAX_SCALE));
  const zoomOut = () => setScale((s) => Math.max(Number((s - SCALE_STEP).toFixed(2)), MIN_SCALE));
  const resetZoom = () => setScale(1);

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
          title={t('mermaid.zoomOut')} aria-label={t('mermaid.zoomOut')}>
          <ZoomOut className="h-3.5 w-3.5" />
        </Button>
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={zoomIn}
          title={t('mermaid.zoomIn')} aria-label={t('mermaid.zoomIn')}>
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
      <div className={`overflow-auto px-3 pb-3 ${title ? 'pt-3' : 'pt-11'}`} style={{ minHeight: 100 }}>
        {loading ? (
          <div className="flex items-center justify-center h-32 text-muted-foreground text-sm">{t('mermaid.rendering')}</div>
        ) : error ? (
          <div className="p-3 bg-destructive/10 text-destructive text-sm rounded">
            <div className="font-medium mb-1">{t('mermaid.failedTitle')}</div>
            <pre className="text-xs whitespace-pre-wrap font-mono">{error}</pre>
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
          <div className="flex-1 overflow-auto p-4">
            <DiagramHost svg={svg} scale={scale} />
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
}
