/**
 * SVG → 位图前置净化：把 `<foreignObject>`（mermaid 的 HTML 标签）换成等价 SVG `<text>`。
 *
 * 为什么必须换（Chromium 实测）：只要 SVG 里带 `<foreignObject>`，把它当图像载入再 `drawImage`
 * 到画布，画布就被标记为 not origin-clean，随后 `toBlob` / `toDataURL` 直接抛
 * `SecurityError: Tainted canvases may not be exported`。
 * mermaid 默认用 HTML 标签（`htmlLabels`），flowchart / stateDiagram / classDiagram 产出的 SVG
 * **必然**含 `<foreignObject>`——所以「下载 PNG」在真实浏览器里是 100% 失败的，不是偶发。
 *
 * 换法：把标签挂进离屏但已渲染的容器，按**浏览器真实渲染出的行盒**（Range 实测每个文字片段的
 * 屏幕矩形）生成 `<text>`/`<tspan>`，位置、字号、颜色、字重、背景、断行全部照实取——
 * 不重新测量、不猜折行（实测：自己量宽度再折行会把边标签多折一行、溢出标签底框）。
 * 换不动的（公式、嵌入图片、量不到尺寸）**显式抛错**，绝不静默丢内容。
 */

const SVG_NS = 'http://www.w3.org/2000/svg';
const TRANSPARENT = /^(transparent|rgba\(0,\s*0,\s*0,\s*0\))$/i;
const SKIP_TEXT_PARENTS = new Set(['STYLE', 'SCRIPT', 'NOSCRIPT', 'TEMPLATE']);

export type SvgRasterUnsupportedReason = 'formula' | 'embedded-image' | 'unmeasurable';

/** 明确「这份 SVG 转不成位图」的原因，供上层翻成用户可读的提示。 */
export class SvgRasterUnsupportedError extends Error {
  readonly reason: SvgRasterUnsupportedReason;

  constructor(reason: SvgRasterUnsupportedReason) {
    super(`svg-raster-unsupported:${reason}`);
    this.name = 'SvgRasterUnsupportedError';
    this.reason = reason;
  }
}

export interface ForeignObjectReport {
  /** 已换成 SVG `<text>` 的标签数 */
  converted: number;
  /** 位于 `<switch>` 内、移除后由 mermaid 自带的后备 `<text>` 接管 */
  fallback: number;
  /** 标签本身没有可见文字，直接移除（无内容可丢） */
  empty: number;
}

interface ScreenRect { left: number; top: number; right: number; bottom: number }
interface Box { x: number; y: number; width: number; height: number }
interface Segment { text: string; rect: ScreenRect; style: CSSStyleDeclaration }
interface Line { segments: Segment[]; rect: ScreenRect }

export const hasForeignObject = (markup: string): boolean => /<foreignObject\b/i.test(markup);

const unionRect = (a: ScreenRect, b: ScreenRect): ScreenRect => ({
  left: Math.min(a.left, b.left),
  top: Math.min(a.top, b.top),
  right: Math.max(a.right, b.right),
  bottom: Math.max(a.bottom, b.bottom),
});

const centerY = (rect: ScreenRect): number => (rect.top + rect.bottom) / 2;

const rectOf = (el: Element): ScreenRect => {
  const r = el.getBoundingClientRect();
  return { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
};

const normalizeText = (raw: string): string => raw.replace(/\s+/g, ' ').trim();

/**
 * 一个文本节点实际占了几行、各行是哪几个字。
 *
 * 单行直接取整段；跨行时逐字符探测（Range 的矩形 top 变化即换行），
 * 这样断行位置与浏览器排版**完全一致**，不靠 measureText 猜。
 */
const lineBoxesOfTextNode = (node: Text): { text: string; rect: ScreenRect }[] => {
  const data = node.data;
  if (!normalizeText(data)) return [];

  const range = document.createRange();
  range.selectNodeContents(node);
  const rects = Array.from(range.getClientRects()).filter((r) => r.width > 0 && r.height > 0);
  if (rects.length <= 1) {
    const rect = rects[0]
      ? { left: rects[0].left, top: rects[0].top, right: rects[0].right, bottom: rects[0].bottom }
      : rectOf(node.parentElement ?? node.parentNode as Element);
    return [{ text: normalizeText(data), rect }];
  }

  const lines: { text: string; rect: ScreenRect }[] = [];
  let currentText = '';
  let currentRect: ScreenRect | null = null;
  for (let i = 0; i < data.length; i += 1) {
    range.setStart(node, i);
    range.setEnd(node, i + 1);
    const r = range.getBoundingClientRect();
    const char = data[i];
    if (r.width === 0 || r.height === 0) {
      currentText += char;
      continue;
    }
    const rect: ScreenRect = { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
    if (!currentRect || Math.abs(rect.top - currentRect.top) > Math.max(1, r.height / 2)) {
      if (currentRect && normalizeText(currentText)) lines.push({ text: normalizeText(currentText), rect: currentRect });
      currentText = char;
      currentRect = rect;
    } else {
      currentText += char;
      currentRect = unionRect(currentRect, rect);
    }
  }
  if (currentRect && normalizeText(currentText)) lines.push({ text: normalizeText(currentText), rect: currentRect });
  return lines;
};

/** 收集标签里全部可见文字片段（按文档顺序），每个片段带自己的计算样式。 */
const collectSegments = (fo: Element): Segment[] => {
  const walker = document.createTreeWalker(fo, NodeFilter.SHOW_TEXT);
  const segments: Segment[] = [];
  let node = walker.nextNode();
  while (node) {
    const parent = (node as Text).parentElement;
    if (parent && !SKIP_TEXT_PARENTS.has(parent.tagName.toUpperCase())) {
      const style = window.getComputedStyle(parent);
      for (const line of lineBoxesOfTextNode(node as Text)) {
        segments.push({ text: line.text, rect: line.rect, style });
      }
    }
    node = walker.nextNode();
  }
  return segments;
};

/** 同一行盒里的片段（`<b>`、`<span>` 等）合并成一行；垂直中心相近即同一行。 */
const mergeIntoLines = (segments: Segment[]): Line[] => {
  const lines: Line[] = [];
  for (const segment of segments) {
    const last = lines[lines.length - 1];
    const tolerance = Math.max(1, (segment.rect.bottom - segment.rect.top) / 2);
    if (last && Math.abs(centerY(last.rect) - centerY(segment.rect)) <= tolerance) {
      last.segments.push(segment);
      last.rect = unionRect(last.rect, segment.rect);
    } else {
      lines.push({ segments: [segment], rect: segment.rect });
    }
  }
  return lines;
};

/**
 * 屏幕矩形 → `space` 的用户坐标系。
 *
 * 不能用 `foreignObject.getBBox()`：mermaid 给它写的是 `10 × 标签宽` 的占位尺寸，
 * 照它定位文字会飞出节点框。也不能用根 SVG 的 CTM：标签可能嵌在带 transform 的 `<g>` 里，
 * 替换文本要放回同一个父级坐标系。
 */
const toUserBox = (rect: ScreenRect, matrix: DOMMatrix): Box => {
  const det = matrix.a * matrix.d - matrix.b * matrix.c;
  const toUser = (px: number, py: number) => ({
    x: (matrix.d * (px - matrix.e) - matrix.b * (py - matrix.f)) / det,
    y: (matrix.a * (py - matrix.f) - matrix.c * (px - matrix.e)) / det,
  });
  const a = toUser(rect.left, rect.top);
  const b = toUser(rect.right, rect.bottom);
  return {
    x: Math.min(a.x, b.x),
    y: Math.min(a.y, b.y),
    width: Math.abs(b.x - a.x),
    height: Math.abs(b.y - a.y),
  };
};

/**
 * 文字样式一律走**内联 style**，不能用 presentation attribute。
 *
 * mermaid 的 `<style>` 里有 `.label text { text-anchor: middle }` 这类规则，优先级高于
 * presentation attribute——实测照属性写会被它盖掉，整行左移半个行宽、长标签直接被画布裁掉。
 */
const applyTextStyle = (el: SVGElement, style: CSSStyleDeclaration) => {
  const s = el.style;
  s.setProperty('text-anchor', 'start');
  s.setProperty('dominant-baseline', 'central');
  if (style.fontFamily) s.setProperty('font-family', style.fontFamily);
  if (style.fontSize) s.setProperty('font-size', style.fontSize);
  if (style.color) s.setProperty('fill', style.color);
  if (style.fontWeight && style.fontWeight !== 'normal' && style.fontWeight !== '400') {
    s.setProperty('font-weight', style.fontWeight);
  }
  if (style.fontStyle && style.fontStyle !== 'normal') s.setProperty('font-style', style.fontStyle);
};

const convertOne = (fo: Element): 'converted' | 'empty' => {
  if (fo.querySelector('math, mjx-container, .katex')) throw new SvgRasterUnsupportedError('formula');
  if (fo.querySelector('img, image, svg, canvas, video, iframe')) {
    throw new SvgRasterUnsupportedError('embedded-image');
  }

  const parent = fo.parentNode as Element | null;
  const matrix = parent ? (parent as SVGGraphicsElement).getScreenCTM?.() : null;
  if (!parent || !matrix || !(matrix.a * matrix.d - matrix.b * matrix.c)) {
    throw new SvgRasterUnsupportedError('unmeasurable');
  }

  const lines = mergeIntoLines(collectSegments(fo));
  if (!lines.length) {
    fo.remove();
    return 'empty';
  }

  const label = fo.querySelector('div, span, p') ?? fo;
  const background = window.getComputedStyle(label).backgroundColor?.trim();
  if (background && !TRANSPARENT.test(background)) {
    const box = toUserBox(rectOf(label), matrix);
    const rect = document.createElementNS(SVG_NS, 'rect');
    rect.setAttribute('x', String(box.x));
    rect.setAttribute('y', String(box.y));
    rect.setAttribute('width', String(box.width));
    rect.setAttribute('height', String(box.height));
    rect.style.setProperty('fill', background);
    parent.insertBefore(rect, fo);
  }

  for (const line of lines) {
    const text = document.createElementNS(SVG_NS, 'text');
    applyTextStyle(text, line.segments[0].style);
    for (const segment of line.segments) {
      const box = toUserBox(segment.rect, matrix);
      const tspan = document.createElementNS(SVG_NS, 'tspan');
      tspan.setAttribute('x', String(box.x));
      tspan.setAttribute('y', String(box.y + box.height / 2));
      applyTextStyle(tspan, segment.style);
      tspan.textContent = segment.text;
      text.appendChild(tspan);
    }
    parent.insertBefore(text, fo);
  }
  fo.remove();
  return 'converted';
};

/**
 * 就地替换 `root` 子树里的全部 `<foreignObject>`。
 * 必须在**已挂载并渲染**的 SVG 上调用（要读屏幕矩形与计算样式）。
 */
export function replaceForeignObjectsWithText(root: Element): ForeignObjectReport {
  const report: ForeignObjectReport = { converted: 0, fallback: 0, empty: 0 };
  const targets = Array.from(root.getElementsByTagName('*'))
    .filter((el) => el.tagName.toLowerCase() === 'foreignobject');

  for (const fo of targets) {
    const parent = fo.parentElement;
    // mermaid 的 `<switch>`：foreignObject 与后备 `<text>` 并存，移除后浏览器自动渲染后备文本
    if (parent && parent.tagName.toLowerCase() === 'switch'
      && Array.from(parent.children).some((child) => child !== fo)) {
      fo.remove();
      report.fallback += 1;
      continue;
    }
    if (convertOne(fo) === 'converted') report.converted += 1;
    else report.empty += 1;
  }
  return report;
}

/**
 * 产出可安全光栅化的独立 SVG 文本：挂载 → 替换 foreignObject → XML 序列化 → 卸载。
 * 传入的 markup 应当已带绝对宽高（否则测量比例不是 1:1）。
 */
export function toStandaloneSvg(markup: string): { markup: string; report: ForeignObjectReport } {
  const host = document.createElement('div');
  host.setAttribute('aria-hidden', 'true');
  // 离屏但保持布局：display:none 会让 getBoundingClientRect / getComputedStyle 失效
  host.style.cssText = 'position:fixed;left:-10000px;top:0;visibility:hidden;pointer-events:none;';
  host.innerHTML = markup;
  document.body.appendChild(host);
  try {
    const root = host.querySelector('svg');
    if (!root) throw new Error('SVG 根节点缺失，无法导出图片');
    const report = replaceForeignObjectsWithText(root);
    return { markup: new XMLSerializer().serializeToString(root), report };
  } finally {
    host.remove();
  }
}
